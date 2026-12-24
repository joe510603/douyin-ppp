"""抖音网页端操作：按抖音号找人 → 拉他最近的作品 → 在作品下发一条留言。

实现思路（也是这个工具最关键的取舍）：
- 不逆向签名（a_bogus/X-Bogus 天天变），而是「让页面自己发请求」：
  用 Playwright 打开搜索页/主页/视频页，页面自己带签名调内部接口，
  我们只监听响应（page.on("response")）把 JSON 抓下来。
  这样接口怎么变签名都不用管，页面能出来我们就能拿到数据。
- 写操作（发评论）走 UI：点评论框 → 输入 → 发送，然后监听 publish 响应确认结果。
  比直接构造请求稳，也更接近真人操作。
"""
from __future__ import annotations

import json
import pathlib
import random
import threading
import time
import urllib.parse
from typing import Any, Callable, Optional


from playwright.sync_api import Page, Response

DOUYIN = "https://www.douyin.com"

# ================================================================
# 风控 / 验证信号
# ================================================================
# 「要人来验证」→ 停下叫人
# 「账号被限制」→ 直接停，扫码没用
#
# 踩过的坑（2026-11-11 实测）：抖音发评论时会弹**「接收短信验证码」**对话框
# 「为确保是本人操作抖音账号，请输入当前手机号 xxx 收到的短信验证码」。
# 这个弹窗**不在**常见的验证码关键词里 → 之前完全没被识别，
# 于是流程一路走下去，最后被误判成「账号被限流（软风控）」。
#
# 教训：抖音要「本人操作验证」时可能用**短信**而不是图形验证码，
# 关键词必须覆盖弹窗的**实际文案**，不能只认「安全验证」四个字。
VERIFY_TEXTS = (
    "请完成安全验证",
    "安全验证",
    "验证码控件",
    "接收短信验证码",
    "为确保是本人操作",
    "请输入验证码",
    "获取验证码",
    "短信验证码",
)

# 账号被限制的信号——这些不是「人来验证一下」能解决的
#
# ⚠️ 这里的词要**明确表示限制**。「请稍后再试」原来也在表里，
# 但它太泛了——网络抖一下、页面加载慢，页面都可能写这句，
# 判成限流会直接锁 120 分钟 + 发一条「扫码没用」的错误通知。
# 误判「限流」的代价太大，宁可漏判也不能乱判。
LIMIT_TEXTS = (
    "操作频繁",
    "访问频繁",
    "账号存在异常",
    "环境异常",
)

RISK_TEXTS = VERIFY_TEXTS + LIMIT_TEXTS

# ================================================================
# 停手的类型（统一词汇表）
# ================================================================
#   verify：平台要人工验证（短信/扫码/图形）→ 叫人，停下等他
#   limit ：账号被限制 → 直接停，扫码没用
#   login ：登录态没了 → 叫人扫码
#   search：**搜索接口**被限流（账号是好的！）→ 停手，但不用扫码
#
# 之前 worker 用「captcha」、异常用「verify」，两套词 → 日志里出现过
# 「触发风控：抖音要求验证本人操作」紧跟着「账号被限流（软风控）」这种自相矛盾。
# 现在统一成一种写法。
#
# ⚠️ search 必须单独一种，不能塞进 limit（2026-11-12）：
# 抖音 web 端搜索接口会**静默限流**——不报错、不提示，就是给你一个空的
# user_list。账号本身完全正常（浏览、发评论都不受影响，手机 App 也能搜到）。
# 把它当「账号被限流」会锁 120 分钟冷却 + 发一条「扫码没用」的错误通知，
# 方向完全错：这里该做的是**少搜索、等一等**，不是扫码。
KIND_VERIFY = "verify"
KIND_LIMIT = "limit"
KIND_LOGIN = "login"
KIND_SEARCH = "search"
# 私信通道单独被限（2026-11-15 加）
#
# 为什么要单独一种：私信被限 ≠ 账号被限 ≠ 评论发不出去。
# 以前私信熔断直接抛 RiskControl → 整个触达停手，
# 告警还用的是「评论被静默吞」那段文案 → 又是误导又是白停。
# 现在私信熔断只停私信通道，评论照发，告警也只说私信的事。
KIND_DM = "dm"

# 作品列表接口单独被降级（2026-11-26 加）
#
# 为什么单独一种：抖音把「主页作品列表」这个接口静默降级时，
# 页面自己发的请求会回到 **HTTP 200 + 0 字节**，主页的作品网格也渲染不出来。
# 这跟账号被限、搜索被限、私信被限**都���一样**：
#   · 账号照常能用（弹幕在收、私信能发、资料接口正常）
#   · 只有「取作品列表」这一条路被挡
# 以前把它当成「这个人没作品」→ 改发私信 + 永久标记 no_works，
# 于是**有作品的人被私信消耗掉、再也不会留言**（抽样 14 条里 9 条是误判）。
# 现在：抓不到 = 「不知道」→ 退回队列等通道恢复，绝不当成「没有」。
KIND_WORKS = "works"

# ---- 私信失败的三种分类（2026-11-15 加）----
#
# 为什么��要分：以前私信发不出去只有「成功/失败」两种，
# 连续 2 条失败就判「私信功能被限了」并**停掉整个触达**。
# 但实测 2026-11-15 那 4 条失败全是「对方主页上没有私信按钮」
# —— 那是**对方**关了私信，跟我们的账号一点关系没有，
# 而账号好得很：停手之后又连发 3 条评论全部成功。
#
# 停手 = 白白放弃当轮所有评论触达机会，这个代价比跳过一条线索大得多。
#
#   target_unavailable → 对方关了私信 → 这条永远发不出去 → 跳过，**不计数、不停手**
#   env_issue          → 我们的环境问题（输入框没渲染等）→ 跳过，**不计数、不停手**
#   platform_blocked   → 平台把私信拦了 → **只有这一种**才可能是账号被限流
DM_FAIL_TARGET = "target_unavailable"
DM_FAIL_ENV = "env_issue"
DM_FAIL_BLOCKED = "platform_blocked"


def normalize_kind(kind: str) -> str:
    """把各种写法统一成 verify / limit / login / search / dm"""
    k = (kind or "").strip().lower()
    if k in ("verify", "captcha", "验证码", "验证"):
        return KIND_VERIFY
    if k in ("login", "登录"):
        return KIND_LOGIN
    if k in ("search", "搜索", "搜索接口"):
        return KIND_SEARCH
    if k in ("dm", "私信", "私信被限"):
        return KIND_DM
    if k in ("works", "作品", "作品列表", "作品接口"):
        return KIND_WORKS
    return KIND_LIMIT


class DouyinError(Exception):
    pass


class NotLoggedIn(DouyinError):
    pass


class RiskControl(DouyinError):
    """验证码 / 操作频繁 / 账号异常：必须停下来，不能硬刚。

    ``kind`` 决定怎么处理：
    - ``verify``：要人工验证（短信验证码 / 图形验证码）→ 叫人，停下等他
    - ``limit``：账号被限制 → 直接停，扫码没用

    把它放在异常里而不是靠调用方重新匹配关键词，
    是为了**只有一套判据**——两处判据迟早会漂。
    """

    def __init__(self, message: str, kind: str = "limit"):
        super().__init__(message)
        self.kind = kind


class NoWorks(DouyinError):
    """这个人没有公开作品（或作品全私密），没法留言。属于「跳过」，不是故障。"""


class DmUnavailable(DouyinError):
    """私信通道**临时**不可用 —— 跟「这个人没作品」完全两回事。

    2026-11-27 用户要求：「私信可以设置上限，但是私信停了，触达不要停」。

    两种情况：
      · 私信额度用完了（今天的 dm_daily_limit 发完了）
      · 私信通道被平台限了（正在冷却）

    ⚠ 以前这两种都抛 ``NoWorks`` → 线索被判成 **skipped 终态**，
      这些人从此**再也不会被留言**——而私信停是**我们这边**的临时状态，
      跟这个人能不能被联系没关系。属于冤案。

    现在：退回 pending 等恢复（明天额度有了 / 冷却过了再来），
    触达**不停**，别的线索照发。
    """


class WorksUnreachable(DouyinError):
    """**作品列表抓不到** —— 不是「这个人没有作品」。

    2026-11-26 实测（探针证据，实验组+对照组一致）：
        · 页面自己发的 ``/aweme/v1/web/aweme/post/`` 回到 **HTTP 200 + 0 字节**
        · 主页作品网格（``[data-e2e="user-post-list"]``）里 **0 条**
        · 老接口 ``iesdouyin /web/api/v2/aweme/post/`` 同样 **0 字节**
        · 同期资料接口正常（4365 字节，aweme_count 拿得到）、弹幕正常、私信能发
          → 只有「取作品列表」这一条路被平台降级（IP 级）

    以前把这种「抓不到」当成「没有作品」→ 改发私信 + 永久标记 no_works，
    结果 **543 条线索被误判**（抽样 14 条里 9 条实际有 5~107 条作品），
    有作品的人被私信消耗掉，而且因为 no_works 标记，再也不会去留言。

    **「看不见」≠「不存在」**：抓不到必须是「不知道」，
    退回队列等通道恢复，不能当成业务结论。

    ``diag``：结构化的诊断（2026-11-27 加）——
    外层要用它拼告警文案，别去解析 ``str(e)``（文案会漂）。
    取值：
      · ``"session"`` 主页压根没渲染出来 → **整个会话**被降级了
      · ``"endpoint"`` 作品接口回了空响应体 → 这一条路被降级
      · ``""`` 没归类
    """

    def __init__(self, message: str = "", diag: str = ""):
        super().__init__(message)
        self.diag = diag or ""


class SessionDegraded(WorksUnreachable):
    """**整个网页版会话被降级了** —— 不是「这个人没作品」，也不是「这个人没了」。

    2026-11-27 20:57 实测（线上抓的）：
        抖音把我们的会话降级时，**主页被换成「用户不存在」的壳页**
        （正文 533 字，页面连作品列表的请求都不发）。

    ⚠ 最坑的地方：壳页里写着「用户不存在」，
      老代码直接判「这个抖音号死了」→ 线索记 ``not_found`` →
      累计 3 次就判 ``skipped`` **终态** → **真客户被冤死**。

      实测同一个人（悲伤Kitty猫）4 次渲染正常、1 次变壳页 ——
      账号好好的，是我们瞎了。

    所以「用户不存在」必须**拿一个必然存在的账号做对照**才能下结论
    （2026-11-15 的教训：官方号对照才是决定性证据）。
    对照账号也显示不存在 → 是我们被降级了 → 这条退回队列，不消耗。

    它继承 ``WorksUnreachable``：会话降级时作品列表当然也抓不到，
    计数、熔断、告警走同一套（只停作品/会话通道，别的照发）。
    """


class LeadNotFound(DouyinError):
    """这个人搜不到（抖音号改名 / 注销 / 被隐藏）。属于「跳过」，**不是故障**。

    为什么单独一个类型（2026-11-12 用户反馈）：
    「连续搜不到人」被算成「连续 N 次异常」→ 3 条就停手。
    但搜不到人本来就是**大量存在的正常情况**（线索池里很多号早就失效了），
    拿它当异常等于因为「正常的坏数据」把整轮掐断，效率极低。

    它**不计入**连续异常计数，所以不会触发「连续 N 次异常，主动停手」。
    真出故障（网络断了、页面打不开、风控）照样会停。
    """


class SearchUnavailable(DouyinError):
    """搜索接口返回不了任何结果 —— 限流或故障。

    跟 ``LeadNotFound`` 的区别（本轮最关键的一处区分，2026-11-12）：

    - ``LeadNotFound``：搜索接口**正常返回了用户**，只是目标不在里面
      → 说明这个人真的改名/注销了 → 正常业务结果，跳过，不算故障
    - ``SearchUnavailable``：搜索接口**一个用户都没返回**
      → 接口坏了 / 被限流 → 真故障，该停手

    ⚠️ 别跟「要求验证」搞混：抖音要你过拼图验证才能搜人时，
    响应里会带 ``search_nil_info.search_nil_type="verify_check"``，
    那种情况 ``_search`` 会先抛 ``RiskControl(kind=verify)``
    （走「叫人过验证码 → 验证完自动接着跑」那条路），
    根本到不了这个异常。

    为什么还要区分：
    用户抽查「999999101、999999102、999999103」，说手机上都能搜到。
    实际上 web 端搜索这边要么被限流、要么被要求验证——
    抖音不报错、不弹提示，就是给你一个空的 user_list
    （实测 status_code=0、cursor=10、user_list=[]），首页推荐流完全正常。

    之前这两种情况都当成「搜不到」，于是：
    - 被限流时，程序以为「这些人都失效了」，接着往下跑 → 纯空转
    - 真正失效的号，反而混在限流里看不出是哪回事

    所以判断口径是：**接口有没有返回用户**（而不是有没有搜到目标）。
    """


class SearchNotReady(DouyinError):
    """搜索**动作根本没在页面上跑起来** —— 这不是限流

    为什么要有这个类型（2026-11-13 实测）：
    「搜不到用户」一直有两种含义被混为一谈：
      a) 抖音被限流 → 真的停手
      b) **页面压根没发起搜索**（搜索框没渲染出来 / 回车没触发 / 点了 tab 但接口没对上）
         → 这跟限流毫无关系，是**我们自己没把搜索做出来**

    怎么分清（靠证据，不靠猜）：
      · 抓到了 ``discover/search`` 响应、里面 ``user_list`` 是空的 → 抖音限流（a）
      · **一个**用户列表响应都没抓到 → 搜索动作没跑起来（b）

    证据来自 2026-11-13 的现场日志：
      12:36:58 判「搜索接口被限流」（探针搜「小米」也空）
      12:38:31 同样的搜索 **16.7 秒就成功了**
    —— 抖音的限流窗口活不过 90 秒，却被当成了铁证，
    于是白等 90~120 秒慢档，还把线索退回队列。

    处理：退回 pending 下一轮再试，**不切慢档、不算异常停手**
    （真限流才值得退避；这是偶发的自己做坏了）。
    """


class Douyin:
    def __init__(self, page: Page, shot_dir: str | pathlib.Path | None = None,
                 log: Callable[[str], None] = print,
                 profile_dir: str | pathlib.Path | None = None):
        self.page = page
        self.log = log
        self.profile_dir = str(profile_dir or "")
        self.shot_dir = pathlib.Path(shot_dir) if shot_dir else None
        if self.shot_dir:
            self.shot_dir.mkdir(parents=True, exist_ok=True)
        # 抖音的风控裁决（来自 passport/safe/query_decision/）
        #   account_flow = "verify" → 要本人验证（短信/扫码），不是被限流
        #   account_flow = "block"  → 账号被限制
        # 这是平台自己给的结论，比我们猜页面文案准得多。
        #
        # ⚠️ 必须带时间戳：这个状态是「粘」的——
        # 人工验证通过之后如果不清掉，下一条线索会在**搜索阶段**
        # 就被自己的旧状态拦死（实测 2026-11-11：验证完第一条，第二条直接停）。
        self.verify_flow = ""
        self.verify_flow_at = 0.0
        self.verify_ways: list[str] = []
        # 这个人是不是「私密账号」（作品仅自己可见）
        # 只在**打开他的主页之后**才有意义 —— 别的页面上判断是假的。
        self.is_private_account = False
        # ---- 搜索接口的健康状态 ----
        # 抖音 web 端搜索会**静默限流**：不报错、不提示，就是给你一个空的
        # user_list（实测 status_code=0、cursor=10、user_list=[]）。
        # 所以「搜某人返回 0 个用户」有两种完全不同的含义，
        # 得靠探针（搜一个一定搜得到的词）才能分清。
        #
        # ⚠️ 这里存的是**三态**，不是布尔（2026-11-13）：
        #   ok        = 接口正常
        #   throttled = 抖音真限流（回话了，只是用户列表是空的）
        #   not_run   = 搜索动作压根没跑起来（**不是限流**，是自己没做成）
        # 以前只有布尔，把 not_run 也当成 throttled →
        # 白等 90~120 秒慢档，还白白丢掉一批线索。
        self._search_health_at = 0.0
        self._search_health_state = "ok"
        # ---- 对照账号（2026-11-27 加）----
        #
        # 一个「必然存在」的账号（自家门店号），用来回答：
        # 「页面说这个人不存在」——是**他真没了**，还是**我们被降级了**？
        #
        # 降级时主页会被换成「用户不存在」的壳页 → 老代码当成账号失效 →
        # 线索记 not_found → 累计 3 次判 skipped **终态** → 真客户被冤死
        # （2026-11-27 20:57 实测：同一个人 4 次正常、1 次变壳页）。
        #
        # 缓存 10 分钟：降级是**持续状态**，不用每条线索都去对照一次。
        self._control_sec_uid = ""
        self._control_ok = False
        self._control_checked_at = 0.0
        self._control_have = False
        # 资料查询缓存（sec_uid → 资料 dict|None）
        self._profile_cache: dict[str, dict | None] = {}
        self._search_health_reason = ""
        # 最近一次搜索返回的用户（批量缓存 sec_uid 用）
        self.last_search_users: list[dict] = []
        # 主页作品缓存（sec_uid → 作品列表）
        # 已知 sec_uid 时「定位」和「挑作品」合成一次开页面，省一半时间
        self._works_cache: dict[str, list[dict]] = {}
        # ---- 最近一次「取作品列表」的可信度（2026-11-26 加）----
        #
        # status 只有三种：
        #   ok     = 真拿到作品了
        #   empty  = **确实**没有作品（接口正常返回、aweme_list 是空数组）
        #   failed = **抓不到**（接口 200 但响应体是空的 / 压根没响应 / 页面没渲染）
        #
        # 「empty」和「failed」的区别就是这次修复的全部意义：
        # 以前两者都当成「没作品」→ 私信消耗线索 + 永久标记。
        # 现在只有 empty 才允许私信；failed 抛 WorksUnreachable 退回队列。
        self.last_works_fetch: dict = {"status": "", "detail": ""}
        # ---- 「卡在哪一步」看门狗（2026-12-24 加）----
        #
        # 为什么需要：Playwright 同步 API 里有几个调用**没有超时**
        #   · ``page.evaluate(...)`` —— 等页面主线程返回；页面主线程被卡住就**永久阻塞**
        #   · ``page.title()``      —— 同上
        #   · ``Response.text()``   —— 等响应体到齐；服务端挂着就**永久阻塞**
        # 实测（2026-12-24 夜里 3 次）：批量那一轮每次都停在
        # 「对照账号正常渲染」之后 → 定位到 ``resolve_by_sec_uid`` 里面，
        # 但到底是哪个调用卡住，日志里看不出来 → 只能等 35 分钟看门狗重启。
        #
        # 所以这里记下「当前正在做哪一步」，另开一个线程每 15 秒报一次
        # 「这一步已经 X 秒没回来」→ 下次再卡，**日志里直接写着是哪一步**。
        self._step = ""
        self._step_at = time.time()
        self._lead = ""
        self._rescued = False
        self._step_watchdog: threading.Thread | None = None
        # 停看门狗的信号（每个实例一个）——
        # 旧实例的看门狗必须能停，否则它们会一直报陈旧卡死，
        # 还会杀掉新实例正在用的浏览器（救援是按 profile 杀进程的）。
        self._watchdog_stop = threading.Event()
        # ---- 「现在是在等，不是在跑」----
        #
        # ⚠⚠ 2026-12-24 实测踩到：看门狗分不清「这一步卡住了」和
        #   「主线程在等（两条之间的间隔、等人工验证、等验证码）」。
        #   两者都表现为「一段时间没动静」→ 等待被误报成卡死。
        #   实测：私信成功后要等 90~150 秒（dm_delay_min/max），
        #   这段等待被判成「60 秒没动静」→ 日志刷屏 + 差点误杀浏览器。
        #
        # 所以这里显式区分两种状态：
        #   _idle_until > 0 → 主线程正在**主动等待**（不算卡死，不计时）
        #   _idle_until == 0 → 主线程在**跑步骤**（卡死了才计时）
        self._idle_until = 0.0
        self._idle_reason = ""
        # 看门狗上次**播报**的时间 —— 只用来控制刷屏频率，
        # 不能拿它当「卡住了多久」的计时基准（那会把救援阈值顶到够不着）。
        self._last_report_at = 0.0
        try:
            page.on("response", self._on_decision)
        except Exception:
            pass
        self._start_step_watchdog()

    # ================================================================
    # 「卡在哪一步」看门狗 + 卡死救援
    # ================================================================

    def _start_step_watchdog(self) -> None:
        def _watch() -> None:
            while not self._watchdog_stop.is_set():
                try:
                    # 用 Event.wait 而不是 time.sleep：
                    #   停看门狗时能**立刻**醒过来，不用干等最多 15 秒。
                    if self._watchdog_stop.wait(15):
                        return
                    self._check_stall(time.time())
                except Exception:
                    return

        try:
            self._step_watchdog = threading.Thread(
                target=_watch, name="dy-step-watchdog", daemon=True)
            self._step_watchdog.start()
        except Exception:
            self._step_watchdog = None

    def stop_watchdog(self) -> None:
        """停掉这个实例的看门狗线程

        ⚠⚠ 为什么必须有（2026-12-24 生产实测）：
          每轮触达都新建一个 Douyin 实例 → 每个实例起一个看门狗线程。
          而看门狗线程是 **daemon 且永不退出** → 旧实例的看门狗会一直活着。

          后果实测（修复救援阈值之后才暴露，救援能触发才有这个问题）：
          · 4 个旧实例的看门狗**同时**在报陈旧卡死
            （elapsed 3156 秒 / 3818 秒…，线索却是几小时前的）
          · 更危险：旧实例的看门狗会**杀掉新实例正在用的浏览器** ——
            救援是按 profile 杀进程的，不区分新旧实例！

          所以：实例用完必须把看门狗停掉。
        """
        try:
            self._watchdog_stop.set()
        except Exception:
            pass
        try:
            th = self._step_watchdog
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
        except Exception:
            pass
        try:
            self._step_watchdog = None
        except Exception:
            pass

    def _check_stall(self, now: float) -> None:
        """看门狗的**判定**（抽成独立方法，好单测）

        ⚠ 这个方法里**不能**动 ``self._step_at``（除非是主动等待期）：
          它是「这一步真正开始卡住的时间」。
          以前在这里把它重置成「45 秒前」→ 每轮 elapsed 都被钉回 60 →
          ``elapsed >= 120`` 的救援阈值**永远到不了** →
          救援机制形同虚设（实测 300 秒真卡死，一次都没触发）。

        刷屏频率用独立的 ``_last_report_at`` 控制。
        """
        step = self._step
        if not step:
            return
        # ---- 主动等待期：不算卡死 ----
        #
        # ⚠ 2026-12-24：主线程在等（两条之间的间隔、等人工验证）
        #   时，页面本来就没动静 → 被误报成「没动静」→
        #   日志刷屏，还差点把正常等待当成卡死去杀浏览器。
        if self._idle_until > now:
            # 等待期间**重置计时基准**：等完之后重新开始算，
            # 否则等待前残留的时间会一出来就算成卡死。
            self._step_at = now
            return
        elapsed = now - self._step_at
        if elapsed < 60:
            return
        lead = getattr(self, "_lead", "") or ""
        # 刷屏限流：每 60 秒最多报一次
        # （看门狗 15 秒醒一次 → 不限流的话 120 秒里会报 4 次）
        if now - self._last_report_at >= 60:
            ctx = f"（线索：{lead}）" if lead else ""
            self.log(
                f"  ⏳ 浏览器已经 {int(elapsed)} 秒没有新动静了"
                f"{ctx}　最后一步：{step or '（未标记）'}"
            )
            self._last_report_at = now
        # ⚠ 真的卡死超过 2 分钟 → **杀掉浏览器进程**救援
        #
        # 为什么必须杀进程（2026-12-24 实测）：
        #   页面主线程被卡死时，Playwright 的**任何**调用都回不来 ——
        #   连 ``locator.inner_text(timeout=8000)`` 的超时都**不生效**
        #   （实测卡了 74 秒以上，超时一次都没触发）。
        #   进程一死，驱动端报 "Target closed"，
        #   那个阻塞的调用就抛异常回来了 → 这一轮结束 → 下一轮重建。
        #   比「重启整个服务」快一个数量级。
        #
        # ⚠ 救援判断**不受刷屏限流影响**（限流只挡日志，不挡救援）。
        if elapsed >= 120 and not self._rescued:
            self._rescue(step, lead)

    def _mark_step(self, step: str) -> None:
        """标记「现在在做哪一步」（给看门狗用）"""
        try:
            self._step = step
            self._step_at = time.time()
        except Exception:
            pass

    def enter_idle(self, seconds: float, reason: str = "") -> None:
        """告诉看门狗「接下来这段时间是**主动等待**，不是卡死」

        ⚠ 为什么需要（2026-12-24 实测）：
          两条线索之间的间隔是 27~150 秒（私信后更久），
          等人工验证最多 30 分钟。这段时间页面**本来就没动静**，
          但看门狗只看「多久没动静」→ 把正常等待判成卡死 →
          日志刷屏 + 差点误杀浏览器（而那正是它该干的**反过来**的事）。

        用法：``enter_idle(sec, "两条之间的间隔")``，等待结束后不用管，
        下一次 ``_mark_step`` / ``_touch_step`` 会自动恢复计时。
        """
        try:
            self._idle_until = time.time() + max(0.0, float(seconds or 0))
            self._idle_reason = str(reason or "")
        except Exception:
            pass

    def exit_idle(self) -> None:
        """结束「主动等待」，恢复卡死计时"""
        try:
            self._idle_until = 0.0
            self._idle_reason = ""
            self._step_at = time.time()
        except Exception:
            pass

    def _touch_step(self) -> None:
        """刷新「这一步的时间戳」但**保留名字**

        用途：某个调用**正常返回**后，把时间戳推到当前 →
        看门狗就不会把「上一次调用的旧时间戳」当成卡死。
        名字留着是为了给「卡在某个没标记的地方」时提供上下文。
        """
        try:
            self._step_at = time.time()
        except Exception:
            pass

    def set_current_lead(self, text: str) -> None:
        """当前正在处理哪条线索（看门狗报卡死时带上它，方便定位）"""
        try:
            self._lead = str(text or "")[:120]
        except Exception:
            pass

    def _guarded(self, step: str, fn, *args, **kwargs):
        """跑一个可能卡死的浏览器调用：**进去前打标记，出来后刷新时间戳**

        ⚠ 为什么不能只在调用**前**打标记（2026-12-24 实测踩到）：
        第一版调用返回后标记原样留着 → 后面某段**没打标记**的慢操作
        （比如 ``page.content()``）会被看门狗算到上一次那个步骤头上
        → **指错了地方**（实测把「读页面正文」报成卡死点，
          而那次 ``inner_text`` 的超时一次都没触发 → 它根本没卡）。

        现在：调用返回就刷新时间戳（名字留着当上下文）
        → 看门狗只在**真的卡住**时报，而且报的是最后进入的那一步。
        """
        self._mark_step(step)
        try:
            return fn(*args, **kwargs)
        finally:
            self._touch_step()

    def _rescue(self, step: str, lead: str) -> None:
        """卡死救援：杀掉浏览器进程，让那个阻塞的调用抛异常回来

        ⚠ 只杀**我们自己的**触达浏览器（命令行里带本 profile 的），
          不碰用户自己开的浏览器。
        """
        # ⚠⚠ 已经停掉的实例**不许再救援**（2026-12-24）
        #
        #   救援是按 profile 杀进程的，**不区分新旧实例** →
        #   一个已经结束的旧实例（它的看门狗本来就不该再跑）
        #   如果还在救援，会把**新实例正在用的浏览器**杀掉。
        try:
            if self._watchdog_stop.is_set():
                return
        except Exception:
            pass
        self._rescued = True
        try:
            from .browser import kill_browser_processes

            pids: list[int] = []
            if getattr(self, "profile_dir", ""):
                pids = kill_browser_processes(self.profile_dir)
            self.log(
                f"  🚑 浏览器卡死救援：杀掉 {len(pids)} 个进程"
                f"（最后一步：{step or '（未标记）'}）"
            )
        except Exception as e:
            self._log_safe(f"  🚑 浏览器卡死救援失败: {e}")
            return
        # 常驻会话的标志位要清掉 → 下一轮才会重新开浏览器
        try:
            from .browser import Session

            Session.close()
        except Exception:
            pass

    def _eval(self, script: str, *args):
        """跑一段页面 JS —— **带步骤标记**

        ⚠ ``page.evaluate()`` 在 Playwright 同步 API 里**没有超时参数**：
        页面主线程被卡住时它会**永久阻塞**（实测会卡 74 秒以上）。
        标记它至少能让看门狗说出「卡在跑 JS」，
        真卡死时救援机制会杀掉浏览器把它打断。
        """
        self._mark_step("跑页面 JS")
        try:
            return self.page.evaluate(script, *args)
        finally:
            self._touch_step()

    def _log_safe(self, msg: str) -> None:
        """打日志 —— 但**绝不能**因为打日志失败而把异常处理本身搞崩

        （有些场景是用 ``Douyin.__new__`` 造的半成品对象，压根没跑 ``__init__``，
        那时 ``self.log`` 根本不存在。）
        """
        try:
            self.log(msg)
        except Exception:
            pass

    def clear_verify(self) -> None:
        """人工验证通过后调用：清掉「要验证」状态

        不清的话，这个状态会一直挂着，下一条线索刚开跑就被拦死。
        """
        self.verify_flow = ""
        self.verify_flow_at = 0.0
        self.verify_ways = []

    def _verify_pending(self) -> bool:
        """当前是不是「平台刚判了要验证」

        只认**刚刚**的裁决（60 秒内）——过了这个窗口它就是过期状态，
        不该再拦后面的动作。
        """
        if self.verify_flow != "verify":
            return False
        return (time.time() - self.verify_flow_at) < 60

    def _on_decision(self, r: Response) -> None:
        """盯抖音的风控裁决接口

        实测（2026-11-11）：发评论时抖音返回
            account_flow = "verify"
            verify_ways = [mobile_sms_verify, qr_code_verify]
        也就是「要证明是本人操作」，**不是**账号被限流。
        之前没看这个接口，只靠页面文案猜，才误判成限流。
        """
        try:
            if "safe/query_decision" not in (r.url or ""):
                return
            j = json.loads(r.text())
        except Exception:
            return
        d = j.get("data") or {}
        flow = str(d.get("account_flow") or "")
        if flow:
            self.verify_flow = flow
            self.verify_flow_at = time.time()
        ways = []
        for w in (d.get("verify_ways") or []):
            v = w.get("verify_way") or ""
            if v:
                ways.append(v)
        if ways:
            self.verify_ways = ways

    # ------------------------------------------------------------------ 基础
    def _shot(self, tag: str) -> str | None:
        if not self.shot_dir:
            return None
        p = self.shot_dir / f"{tag}_{time.strftime('%Y%m%d_%H%M%S')}.png"
        try:
            self.page.screenshot(path=str(p), full_page=False)
            return str(p)
        except Exception:
            return None

    def _body_text(self) -> str:
        """页面正文 —— ⚠ 必须有超时（2026-12-24）

        原来写的是 ``page.evaluate("document.body ? document.body.innerText : ''")``，
        而 Playwright 同步 API 的 ``evaluate()`` **没有超时参数**：
        它要等页面主线程返回；抖音的降级壳页/卡住的页面会让主线程一直不返回
        → 这个调用**永久阻塞** → 整轮触达停在那一条上
        （实测 2026-12-24 夜里 3 次，每次 35 分钟）。

        改用 ``locator.inner_text(timeout=...)``：
        超时是**客户端**判的，页面再卡也会按时抛 TimeoutError
        → 这里吞掉返回空串 → 上层判「页面没渲染出来」
        → 这条退回队列，**整轮继续**（而不是卡死）。
        """
        try:
            return self._guarded(
                "读页面正文（inner_text）",
                lambda: self.page.locator("body").inner_text(timeout=8000),
            ) or ""
        except Exception as e:
            # ⚠ 这里不能直接用 self.log：异常处理本身再抛一次就很难看了
            self._log_safe(f"  ⚠️ 读页面正文超时/失败（{str(e).splitlines()[0][:60]}）")
            return ""

    def _page_title(self) -> str:
        """页面标题 —— 同样**必须**有超时

        ``page.title()`` 也没有超时参数（它要等页面主线程返回）。
        改用 ``locator.text_content(timeout=...)``：超时是客户端判的，
        页面再卡也会按时抛 → 这里吞掉返回空串。
        """
        try:
            return self._guarded(
                "读页面标题（title）",
                lambda: self.page.locator("title").text_content(timeout=5000),
            ) or ""
        except Exception:
            # ⚠ 不要再退回 ``page.title()``：它没有超时，卡住就是永久阻塞
            return ""

    def _session_broken(self) -> bool:
        """会话是不是被降级了（拿对照账号判断）

        ⚠ 会导航页面（对照账号的主页）→ 只能在**抓取已经结束之后**调用。

        没有对照账号时返回 False（=「不知道」），
        不能把「不知道」说成「会话坏了」。
        """
        if not self._control_sec_uid:
            return False
        try:
            return not self._control_renders()
        except Exception:
            return False

    # ================================================================
    # 对照账号：分清「他没了」和「我们瞎了」（2026-11-27 加）
    # ================================================================

    def set_control_account(self, sec_uid: str) -> None:
        """设一个「必然存在」的对照账号（自家门店号）

        用来回答那个致命的问题：
        「页面说这个人不存在」——是**他真没了**，还是**我们被降级了**？

        没有对照账号时，宁可**不下**「账号没了」的结论：
        冤死一个真客户，比多试一两次的代价大得多。
        """
        self._control_sec_uid = str(sec_uid or "").strip()

    def _control_renders(self, max_age: float = 600.0) -> bool:
        """对照账号能不能正常渲染

        True  = 我们的会话是好的（那「用户不存在」就是真的）
        False = 我们被降级了（那「用户不存在」不可信）

        ⚠ 必须在**打开目标主页之前**调用 ——
          它会导航到对照账号的页面，在目标主页开着的时候调用会把页面导航走。
        """
        if not self._control_sec_uid:
            return False        # 没有对照账号 → 不敢下「账号没了」的结论
        now = time.time()
        if self._control_have and (now - self._control_checked_at) < max_age:
            return self._control_ok
        ok = False
        try:
            self._goto(f"{DOUYIN}/user/{self._control_sec_uid}")
            self.page.wait_for_timeout(900)
            body = self._body_text() or ""
            try:
                title = self._page_title()
            except Exception:
                title = ""
            degraded = (
                "用户不存在" in body or "该用户已注销" in body
                or "账号已注销" in body or "作品不存在" in body
                or "暂时无法查看" in body
                or len(body.strip()) < 60
                or "验证" in title or "验证码" in title
            )
            ok = not degraded
        except Exception:
            ok = False
        self._control_ok = ok
        self._control_have = True
        self._control_checked_at = now
        if ok:
            self.log("  ✓ 对照账号正常渲染 → 会话是好的")
        else:
            self.log("  ⚠️ 对照账号也打不开 → **是我们被降级了**，不是对方的问题")
        return ok

    def check_risk(self) -> None:
        """每次都过一遍风控信号；命中就抛 RiskControl，由调度器整体停机。"""
        url = self.page.url or ""
        if "/verify" in url or "captcha" in url:
            self._shot("risk_captcha")
            raise RiskControl("跳转到安全验证页", kind="verify")

        # 【2026-11-15】抖音的「验证码中间页」——整页被换成验证页，
        # 但它**三个特征都不匹配**旧判据，于是全都漏掉了：
        #   · URL 还是 https://www.douyin.com/（没有 /verify）
        #   · 正文是**空的**（VERIFY_TEXTS 那套关键词匹配不到）
        #   · 没有可见的验证码 iframe（只有 8KB 的壳）
        # 结果：触达以为页面正常，接着往下跑，最后在主页上找不到
        # 「私信」按钮 → 被误判成「对方关了私信」→ 又被误判成「私信被限流」。
        #
        # 判据用它的**标题**（实测就是「验证码中间页」），
        # 外加 HTML 里那个**精确**的字样。
        #
        # ⚠ 不要用「正文空 + HTML 提到 captcha」这种宽判据：
        #   抖音页面**常驻**一个隐藏的 nocaptcha iframe（src 里就有 captcha），
        #   页面还没渲染完时正文也可能是空的 → 那样会天天误报「要人工验证」，
        #   触达动不动就停下来叫人。而「验证码中间页」这五个字
        #   是抖音这个中间页的专属名，正常页面上不会出现。
        try:
            title = self._page_title()
        except Exception:
            title = ""
        try:
            # ⚠ page.content() 没有超时 → 页面主线程卡住时会**永久阻塞**
            # 改用带超时的 locator（实测 locator 的超时是真生效的）
            html = ""
            try:
                self._mark_step("读页面 HTML")
                html = self.page.locator("html").inner_html(timeout=6000) or ""
            except Exception:
                html = ""
            finally:
                self._touch_step()
        except Exception:
            html = ""
        if ("验证" in title) or ("验证码" in title) or ("验证码中间页" in html):
            self._shot("risk_verify_page")
            raise RiskControl(
                f"抖音弹了「{title or '验证码中间页'}」（会话被风控，需要人工过一次验证）",
                kind=KIND_VERIFY)

        # 平台自己的裁决最准：account_flow=verify 就是「要本人验证」
        # 只认刚判的（60 秒内），过期的裁决不该继续拦后面的动作
        if self._verify_pending():
            self._shot("risk_verify")
            ways = "、".join(self.verify_ways) if self.verify_ways else ""
            raise RiskControl(
                "抖音要求验证本人操作才能发评论"
                + (f"（可用的验证方式：{ways}）" if ways else ""),
                kind=KIND_VERIFY)
        txt = self._body_text()
        for kw in VERIFY_TEXTS:
            if kw in txt:
                self._shot("risk_verify")
                raise RiskControl(f"页面要求人工验证（{kw}）", kind="verify")
        for kw in LIMIT_TEXTS:
            if kw in txt:
                self._shot("risk_text")
                raise RiskControl(f"页面提示：{kw}", kind="limit")
        # 抖音页面常驻一个空的 #captcha_container 壳子，count>0 不代表真有验证码。
        # 只有「占位够大 + 里面有文字」才算真验证码。
        #
        # ⚠️ 但光靠这一条不够（2026-11-12 实测踩到）：
        # 搜索被要求验证时，验证码本体在**跨域 iframe** 里
        # （rmc.bytedance.com/verifycenter/captcha/v2），
        # 父页面的 innerText 是**空的** → 「里面有文字」永远不成立
        # → 验证码明明弹出来了，程序却说「没有风控信号」，接着往下跑，
        #    最后把「搜不到人」当成「这些人全失效了」。
        #
        # 所以还得看 iframe 元素本身（它在父页面里，看得到 src 和尺寸）。
        try:
            real_captcha = self._eval(
                """() => {
                  // ① 容器里有文字（老规则）
                  const sels = ['#captcha_container','.captcha_verify_container','.captcha-verify-container'];
                  for (const s of sels) {
                    const el = document.querySelector(s);
                    if (!el) continue;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    if (r.width > 120 && r.height > 60 && (el.innerText || '').trim().length > 0) return true;
                  }
                  // ② 可见的验证码 iframe（跨域，父页面拿不到它的文字）
                  for (const f of document.querySelectorAll('iframe')) {
                    const src = f.getAttribute('src') || '';
                    // 先排除「无验证码」壳子：抖音页面**常驻**一个
                    // rc-verifycenter/rmc-nocaptcha 的 iframe（实测 display:none、0x0），
                    // 它只是验证框架的空壳，不是真的验证码。
                    // 不排除的话，它哪天被渲染成可见的就会误判成「要验证」，
                    // 触达会莫名其妙停下来叫人。
                    if (/nocaptcha/i.test(src)) continue;
                    if (!/verifycenter\\/captcha|captcha\\/v\\d|verify_center|verifycenter/i.test(src)) continue;
                    const r = f.getBoundingClientRect();
                    if (r.width < 60 || r.height < 60) continue;
                    const cs = getComputedStyle(f);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    return true;
                  }
                  return false;
                }"""
            )
        except Exception:
            real_captcha = False
        if real_captcha:
            self._shot("risk_captcha_dom")
            # ⚠️ 必须带 kind：验证码是「要人来验一下」，
            # 不是「账号被限流」。不带 kind 的话，
            # post_comment 的重试逻辑会把它当限流直接抛掉，
            # 走不到「叫人 + 等人工验证 + 回查」那套流程。
            raise RiskControl("出现验证码控件", kind=KIND_VERIFY)

    def cookies_ok(self) -> bool:
        try:
            names = {c["name"] for c in self.page.context.cookies(f"{DOUYIN}/")}
            return "sessionid" in names or "sessionid_ss" in names
        except Exception:
            return False

    def ensure_login(self) -> None:
        if not self.cookies_ok():
            raise NotLoggedIn("没有登录态（cookie 里没有 sessionid），先跑 `python -m dtouch login` 扫码")

    def _goto(self, url: str, wait: str = "domcontentloaded", timeout: int = 45000,
              retries: int = 2) -> None:
        """跳页面，失败重试

        为什么要重试：抖音偶尔会返回 net::ERR_NETWORK_CHANGED
        （本地网络抖动 / 采集器的 WebSocket 太多时更容易碰上）。
        一次失败就放弃的话，整条线索就白跑了。
        """
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                self._guarded(
                    f"打开页面 {url[:60]}",
                    self.page.goto, url, wait_until=wait, timeout=timeout,
                )
                return
            except Exception as e:
                last = e
                if attempt >= retries:
                    break
                self.log(f"  （页面打不开，重试 {attempt + 1}/{retries}）")
                self.page.wait_for_timeout(2000)
        if last is not None:
            raise last

    @staticmethod
    def _parse_jsonish(raw: str) -> list[dict]:
        """抖音的 stream 接口返回的是「多个 JSON 拼在一起」（NDJSON），
        直接 json.loads 会报 Extra data，所以用 raw_decode 一段段切。"""
        out: list[dict] = []
        if not raw:
            return out
        dec = json.JSONDecoder()
        i, n = 0, len(raw)
        while i < n:
            while i < n and raw[i] in " \r\n\t":
                i += 1
            if i >= n:
                break
            try:
                obj, end = dec.raw_decode(raw, i)
                i = end
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                i += 1
        return out

    # 抓响应：先挂监听 → 执行动作 → 边等边解析，直到某条响应满足 expect
    @staticmethod
    def _body_ready(r: Response) -> bool:
        """这个响应的体到齐了没？（没到齐就读会**永久阻塞**）

        Playwright 的 ``Response.text()`` 没有超时参数，而同步 API 里
        ``Response.finished()`` 是**阻塞**的（它等的就是体到齐），
        不能拿来轮询。

        所以这里读它内部的完成标志（``_finished_future.done()``）——
        那是**非阻塞**的。拿不到这个信息时保守地返回 True
        （保持原来的行为，不因为版本差异引入新问题）。
        """
        impl = getattr(r, "_impl_obj", None)
        fut = getattr(impl, "_finished_future", None)
        if fut is None:
            return True
        try:
            return bool(fut.done())
        except Exception:
            return True

    def _capture(self, url_part, action: Callable[[], None], timeout: int = 9000,
                 expect: Callable[[dict], bool] | None = None, settle: int = 600,
                 mid_hook: Optional[Callable[[], None]] = None,
                 pager: Optional[Callable[[], None]] = None,
                 found: Optional[Callable[[list], bool]] = None,
                 page_budget: int = 12000,
                 evidence: Optional[dict] = None,
                 abort_if: Optional[Callable[[], bool]] = None) -> list[dict]:
        """执行 action，同时抓指定接口的响应

        url_part: 匹配 URL 的子串，也可以传一组子串（任一命中就算）
        mid_hook: action 之后、开始等待响应之前执行的回调
                  （用来做「等页面稳定 → 点某个 tab」这类事）
        pager: 首屏出来之后，用来「翻出下一页」的回调（往下滚）
        found: 判断是不是已经找到目标了（参数是已抓到的所有响应）
        page_budget: 翻页最多花多少毫秒
        evidence: 把「到底发生了什么」的证据写进这个 dict（给上层判断用）
        abort_if: 每轮等待前问一次，返回 True 就**立刻放弃等待**、返回已抓到的
                  （用在「动作压根没跑起来」时，别白等满 timeout）
        """
        parts = (url_part,) if isinstance(url_part, str) else tuple(url_part)
        hits: list[Response] = []
        parsed: list[dict] = []
        done: list[bool] = [False]
        cursor: list[int] = [0]

        if evidence is not None:
            evidence.update({"hits": 0, "user_hits": 0, "empty_bodies": 0,
                             "statuses": [], "parsed": 0})

        def on_resp(r: Response) -> None:
            try:
                if any(p in r.url for p in parts):
                    hits.append(r)
            except Exception:
                pass

        def drain() -> None:
            while cursor[0] < len(hits):
                r = hits[cursor[0]]
                # ⚠ 响应体没到齐**不要读**（2026-12-24）
                #
                # ``Response.text()`` 会等响应体**完整到齐**才返回，
                # 而它**没有超时** —— 服务端把头发了、体一直挂着，
                # 这个调用就**永久阻塞**（实测：批量那一轮卡在这里过）。
                #
                # 读之前先问一句「到齐了没」：
                #   · 到齐了 → 正常读
                #   · 没到齐 → 先跳过（cursor 不前进），下一轮再读；
                #     要是它一直不到齐，捕获循环会按自己的 timeout 结束
                #     → 这条线索失败退回队列，**整轮继续**（而不是卡死）。
                if not self._body_ready(r):
                    break
                cursor[0] += 1
                raw = ""
                try:
                    raw = self._guarded("读接口响应体", r.text)
                except Exception:
                    pass
                try:
                    parsed.extend(self._parse_jsonish(raw))
                except Exception:
                    pass
                if evidence is not None:
                    evidence["hits"] += 1
                    try:
                        evidence["statuses"].append(r.status)
                    except Exception:
                        pass
                    if not (raw or "").strip():
                        # 抖音限流最典型的表现：HTTP 200 但**响应体是空的**
                        evidence["empty_bodies"] += 1
                    if any("user_list" in j for j in parsed if isinstance(j, dict)):
                        evidence["user_hits"] += 1
                if expect and any(expect(j) for j in parsed):
                    done[0] = True

        self.page.on("response", on_resp)
        try:
            self._guarded(f"执行抓取动作 {parts[0][:50]}", action)
            # 预热钩子：比如「等搜索结果页出来 → 点『用户』tab」
            if mid_hook:
                try:
                    mid_hook()
                except Exception as e:
                    self.log(f"  （预热动作没成功：{str(e).splitlines()[0][:50]}）")
            end = time.time() + timeout / 1000
            while time.time() < end:
                # 提前放弃：动作压根没跑起来就别白等满 timeout
                # （实测：搜索没跑起来 → 白等 40 秒 → 被误判成「限流」）
                if abort_if is not None:
                    try:
                        if abort_if():
                            break
                    except Exception:
                        pass
                self.page.wait_for_timeout(250)
                drain()
                if done[0]:
                    break
            self.page.wait_for_timeout(settle)
            drain()

            # ---- 翻页：目标常常不在第一页 ----
            #
            # 抖音一次只给 6~10 个用户，后面还有（has_more=1）。
            # 实测（2026-11-13）：999999111 在 cursor=30 那页才出现，
            # 以前只等第一页就下结论「这个人搜不到」→ 线索被永久跳过，
            # 而用户抽查发现这些人**全都搜得到**。
            #
            # 所以首屏之后继续往下滚，逼抖音把下一页吐出来，
            # 直到找到目标 / 抖音说没有下一页 / 翻页预算用完。
            if pager is not None:
                page_end = time.time() + page_budget / 1000
                while time.time() < page_end:
                    if found is not None and found(parsed):
                        break
                    if self._no_more_pages(parsed):
                        break
                    pager()
                    self.page.wait_for_timeout(900)
                    drain()
            if evidence is not None:
                evidence["parsed"] = len([j for j in parsed if j])
            return [j for j in parsed if j]
        finally:
            try:
                self.page.remove_listener("response", on_resp)
            except Exception:
                pass

    def _no_more_pages(self, parsed: list[dict]) -> bool:
        """抖音说「没有下一页了」吗

        只看**用户列表**那个响应的 has_more —— 综合 tab 的响应里
        也有 has_more，但它跟用户列表不是一回事。
        """
        for j in parsed or []:
            if not isinstance(j, dict):
                continue
            if "user_list" in j and j.get("has_more") in (False, 0):
                return True
        return False

    def _scroll_more_users(self) -> None:
        """在搜索结果页往下滚，逼抖音加载下一页用户"""
        try:
            self._guarded('滚动页面', self.page.mouse.wheel, 0, 3000)
        except Exception:
            pass

    # ------------------------------------------------------------ 找人（抖音号）
    def _click_user_tab(self, timeout: int = 12000) -> bool:
        """点搜索结果页的「用户」tab

        为什么必须点（2026-11-11 实测踩到）：

        抖音搜索框按回车后，默认落在「**综合**」tab，返回的是**视频结果**：
        - 请求 general/search/stream（响应体是空的，读不到）
        - 请求 general/search/single?search_channel=aweme_general（214KB，但里面没有 user_list）

        用户列表要**点一下「用户」tab**才会发另一个请求：
            /aweme/v1/web/discover/search/?search_channel=aweme_user_web
        那个接口的响应里**顶层就有 user_list**，才是我们要的东西。

        不点 tab → 一个用户都搜不到，日志全是「搜索无用户结果」。
        （当时 10 条线索全部搜不到，看起来像账号被限流，其实是 tab 没点。）

        tab 的 class 是哈希化的（每次构建都会变），所以只能靠**精确文字 + 可见**来定位。
        """
        end = time.time() + timeout / 1000
        while time.time() < end:
            try:
                clicked = self._eval(
                    """() => {
                      // 优先用抖音自己的 tab class（'semi-tabs-tab' 是稳定的）
                      const named = document.querySelectorAll(
                        '[class*="semi-tabs-tab"], [class*="search-tab"], [class*="tab-item"]');
                      for (const el of named) {
                        if ((el.innerText || '').trim() === '用户') { el.click(); return true; }
                      }
                      // 兜底：精确文本 + 没有子元素 + 可见
                      for (const el of document.querySelectorAll('div,span,a,li')) {
                        if ((el.innerText || '').trim() !== '用户') continue;
                        if (el.children.length !== 0) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 1 || r.height < 1) continue;
                        el.click();
                        return true;
                      }
                      return false;
                    }"""
                )
            except Exception:
                clicked = False
            if clicked:
                return True
            self.page.wait_for_timeout(400)
        return False

    # 抖音在搜索结果里给「为什么搜不到」的结构化说明。
    #
    # 2026-11-12 实测（这是本轮最关键的发现）：
    #   搜索接口不返回用户时，响应里带着
    #       "search_nil_info": {"search_nil_type": "verify_check", ...}
    #   verify_check = **抖音要求先完成安全验证（拼图滑块）才能搜人**。
    #
    # 也就是说这根本不是「限流」，也不是「这些人全失效了」，
    # 而是「你得先过个验证码」。页面会弹一个拼图滑块
    # （rmc.bytedance.com/verifycenter/captcha/v2，跨域 iframe）。
    #
    # 为什么之前一直没认出来：
    #   · 页面正文里没有「安全验证」几个字（验证码在 iframe 里）→ 关键词匹配全落空
    #   · 接口 status_code=0、不报错 → 看起来像「就是没结果」
    # 于是程序一路当成「搜不到人」，把整批线索判成失效。
    #
    # 用平台自己的裁决，比猜页面文案准得多（同 passport/safe/query_decision 那个道理）。
    SEARCH_NIL_VERIFY = "verify_check"

    @staticmethod
    def _search_nil_type(data: list[dict]) -> str:
        """从搜索响应里读 ``search_nil_info.search_nil_type``"""
        for j in data or []:
            if not isinstance(j, dict):
                continue
            nil = j.get("search_nil_info")
            if isinstance(nil, dict):
                t = str(nil.get("search_nil_type") or "").strip()
                if t:
                    return t
        return ""

    # 搜索动作在页面上「真的执行了」的判据：URL 跳到了搜索结果页
    _SEARCH_URL_MARK = "/search/"

    def _type_in_search_box(self, q: str, timeout: int = 3000) -> bool:
        """在**当前页面**的搜索框里输入 q 并回车

        返回 False = 这一页没有可用的搜索框（调用方去回首页）。

        ⚠ 为什么不能直接用 ``.first``（2026-11-13 实测）：
        搜索结果页上有**两个**匹配 ``input[placeholder*="搜索"]`` 的元素 ——
        一个是可见的（"搜索你感兴趣的内容"，392×36），
        另一个是**隐藏的**（尺寸 0×0，是搜索弹层里的那个，placeholder 就叫「搜索」）。
        DOM 顺序一变，``.first`` 就会挑中隐藏的那个，
        ``wait_for(visible)`` 等满 8 秒 → 白等 + 这次搜索直接废掉。
        所以用 ``:visible`` 只挑真正看得见的那个。
        """
        try:
            box = self.page.locator('input[placeholder*="搜索"]:visible').first
            box.wait_for(state="visible", timeout=timeout)
            box.click()
            self.page.wait_for_timeout(random.randint(200, 500))
            box.fill(q)
            self.page.wait_for_timeout(random.randint(200, 500))
            self.page.keyboard.press("Enter")
            return True
        except Exception as e:
            self.log(f"  （这页的搜索框用不了：{str(e).splitlines()[0][:50]}）")
            return False

    def _wait_search_url(self, url_before: str, q: str = "",
                         timeout: float = 8.0) -> bool:
        """等 URL 跳到搜索结果页 —— 证明搜索动作**真的执行了**

        为什么必须有这个判定（2026-11-13 用户亲眼看到的现象）：
        「日志写着『搜索：测试昵称A』，浏览器上却根本没有搜索动作」。
        没有这个判定，代码会白等满 40 秒超时，
        然后把「没搜到」当成「被限流」——
        而其实是自己没把搜索做出来（首页没渲染完 / 回车没触发）。

        抖音搜索完会跳到 ``/jingxuan/search/{关键词}``，
        所以「URL 里有 /search/」就是搜索动作执行了的证据。

        ⚠️ 光比「URL 变了」不够：**搜同一个词**时 URL 可能一模一样
        （探针固定搜「小米」，连着两次就会撞上），
        所以再补一条「URL 里含这个词」的判据。
        """
        needle = urllib.parse.quote(str(q or ""), safe="")
        deadline = time.time() + timeout
        while time.time() < deadline:
            now = self.page.url or ""
            if self._SEARCH_URL_MARK in now:
                if now != url_before:
                    return True
                # URL 没变 → 可能是搜了同一个词，看 URL 里有没有这个词
                if needle and needle in now:
                    return True
            self.page.wait_for_timeout(200)
        return False

    def _search(self, q: str, expect_hit: bool = True,
                want_ids: Optional[list[str]] = None,
                evidence: Optional[dict] = None) -> list[dict]:
        """像真人一样用搜索框搜。

        实测（2026-11）：直接 goto /search/{q}?type=user 页面是空的（SPA 路由不认），
        只有在首页搜索框里输入并回车，跳到 /jingxuan/search/{q} 才会出结果。

        ⚠️ 抖音搜索默认落在「综合」tab（返回视频），
        用户列表**必须点一下「用户」tab**才会请求
            /aweme/v1/web/discover/search/?search_channel=aweme_user_web
        那个接口的响应里顶层就有 ``user_list``。
        （2026-11-11 实测：不点 → 10 条线索全部「搜索无用户结果」，
        看着像账号被限流，其实是 tab 没点、接口对不上。）

        ``expect_hit=False`` 是**探针模式**：不等「搜到目标」，
        只要接口吐出任何一个用户就算成功（用来判断接口死没死）。

        ``want_ids`` = 目标人的抖音号。传了它就会**往下翻页**去找，
        直到找到目标 / 抖音说没下一页了（抖音一次只给 6~10 个人，
        目标常常在第 2、3 页）。

        ``evidence`` = 把「到底发生了什么」写进这个 dict：
          · ``search_ran``  搜索动作在页面上真的执行了吗
          · ``user_hits``   抓到了几个**用户列表**响应（>0 = 抖音回话了）
          · ``hits``        抓到了几个搜索相关响应（>0 但 user_hits=0 = tab 没点上）
        上层靠它分清「真限流」和「我们自己没把搜索做出来」——
        这两件事以前被混为一谈，代价是白等 90 秒 + 白白丢掉一批线索。
        """
        ev: dict = evidence if evidence is not None else {}

        def do_search() -> None:
            """在页面上真的执行一次搜索"""
            url_before = self.page.url or ""
            # 先试**当前页**的搜索框：
            #   · 少加载一次首页 = 快 3~5 秒
            #   · 也少一次「首页还没渲染完、搜索框点不着」的机会
            #     （实测搜索没跑起来时，浏览器上看起来就是「根本没搜」）
            #
            # ⚠ 但浏览器刚启动时页面是 about:blank（连 douyin.com 都不是），
            #   在那儿等搜索框纯属白等 8 秒 —— 直接去首页。
            cur = self.page.url or ""
            if cur and "douyin.com" in cur:
                if self._type_in_search_box(q) and self._wait_search_url(url_before, q, 8):
                    ev["search_ran"] = True
                    return
                # ⚠ 输入进去了、页面却没跳 → 在**当前页**再敲一次
                #   （抖音搜索框有时要再敲一下才触发）。
                #   这比「回首页重搜」快一个数量级 —— 回首页实测要 80+ 秒。
                if self._type_in_search_box(q) and self._wait_search_url(url_before, q, 6):
                    ev["search_ran"] = True
                    return
            # 当前页不行 → 回首页重搜一次
            #
            # ⚠ 只等「响应头」（commit），**不等整页资源**：
            #   实测 2026-11-13，等 domcontentloaded 要 80+ 秒
            #   （首页很重，而且机器上同时跑着直播检测的十几个浏览器），
            #   而搜索框是首屏元素，commit 之后 1~2 秒就点得到。
            #   这一步是触达吞吐的大头：省下 70 秒 × 每一条 = 一轮省 20+ 分钟。
            try:
                self._goto(f"{DOUYIN}/", wait="commit", timeout=20000, retries=0)
            except Exception as e:
                self.log(f"  （回首页失败：{str(e).splitlines()[0][:50]}）")
                ev["search_ran"] = False
                return
            self.page.wait_for_timeout(random.randint(1500, 2500))
            url_before = self.page.url or ""
            if self._type_in_search_box(q, timeout=8000):
                ev["search_ran"] = self._wait_search_url(url_before, q, 10)
            else:
                ev["search_ran"] = False

        def hit(j: dict) -> bool:
            """响应到了就算数，**不强求「搜到目标」**

            ⚠ 这里原来要求「必须搜到目标」才停，于是两种最常见的情况
              每次都要白等满 20 秒超时：
                · 这个人抖音号已经失效（结果里根本没有他）
                · 搜索接口被限流（user_list 是空的）
              实测 2026-11-12 干跑：一条线索两次搜索白烧 40 秒，
              而整条线索的其它部分加起来才 6 秒。

            现在改成：**用户 tab 的响应一回来就停**
            （那个响应带 user_list 字段，空的就是空结果 —— 那是最终答案），
            目标在不在里面，等拿到数据之后另外判。

            ⚠ 只认 user_list 这个键（不认其它形状）：
              免得「综合 tab」那个早到的响应把等待提前截断，
              反而错过「用户 tab」里真正的结果。
            """
            if "user_list" in j:
                return True
            if not expect_hit:
                return bool(self._extract_users([j]))
            return False

        # discover/search = 用户 tab 的接口（user_list 在顶层）
        # general/search  = 综合 tab 的接口（兜底，偶尔也能捞到 user_info）
        #
        # ⚠ timeout 必须给足余量（2026-11-12 实测）：
        #   抖音的**用户列表接口响应要 20 秒**（实测：请求 +6.2s 发出，
        #   响应 +26.2s 才回来；同一次会话里其它搜索接口都是 6 毫秒返回）。
        #   原来超时正好是 20000ms → 响应在临界点回来，经常**刚好错过**
        #   → 被判成「搜不到人」。
        #
        #   这个代价还不止是慢：搜到人之后会把这一页十几个用户的 sec_uid
        #   一起缓存下来，后面十几条线索就能直接开主页、完全不用搜。
        #   搜失败 → 缓存不起来 → 每条每轮都重复付这 20 秒（死循环）。
        # 目标人的抖音号（要翻页找的就是它）
        want = {str(x).strip().lower() for x in (want_ids or []) if str(x or "").strip()}

        def _hit_target(parsed: list[dict]) -> bool:
            """目标是不是已经在结果里了"""
            if not want:
                return False
            for u in self._extract_users(parsed):
                ids = {str(u.get("unique_id") or "").lower(),
                       str(u.get("short_id") or "").lower()}
                if want & ids:
                    return True
            return False

        data: list[dict] = []
        for attempt in range(2):
            ev.update({"search_ran": False, "hits": 0, "user_hits": 0,
                       "empty_bodies": 0, "statuses": [], "parsed": 0})
            data = self._capture(
                ("discover/search", "general/search"),
                do_search, timeout=40000, expect=hit, settle=1500,
                mid_hook=self._click_user_tab,
                pager=self._scroll_more_users if want else None,
                found=_hit_target if want else None,
                page_budget=15000,
                evidence=ev,
                # 搜索动作压根没跑起来 → 别白等满 40 秒
                abort_if=lambda: not ev.get("search_ran"),
            )
            users = self._extract_users(data)
            if users:
                break
            if ev.get("user_hits"):
                # 抖音回话了，只是用户列表是空的 → **这是答案**，不是故障
                break
            # 一个用户列表响应都没有 —— 这**不是限流**：
            #   · search_ran=False → 页面压根没发起搜索（动作没跑起来）
            #   · hits>0           → 只回了综合 tab 的响应（「用户」tab 没点上）
            # 这两种都是**我们自己没把搜索做出来**，重做一遍就好。
            if attempt == 0:
                self.log("  （没拿到用户列表，重做一次搜索）")
                continue
            break
        # 首屏没命中时再多等一会儿（分几段推过来的）
        if not self._extract_users(data):
            self.page.wait_for_timeout(1500)

        # ---- 平台自己说「要验证」→ 直接按验证处理，别当成搜不到 ----
        #
        # 这是 2026-11-12 那个 bug 的根因：
        # 抖音要求先过拼图验证才能搜人，接口就回一个空 user_list，
        # 还贴心地在 search_nil_info 里写明「verify_check」。
        # 以前没人读这个字段 → 程序以为「这些人全失效了」→ 一路空转。
        nil_type = self._search_nil_type(data)
        if nil_type == self.SEARCH_NIL_VERIFY:
            self._shot("search_needs_verify")
            raise RiskControl(
                "抖音要求先完成安全验证才能搜索（搜索结果为空是因为触发了验证）",
                kind=KIND_VERIFY,
            )
        return data

    # 探测搜索接口用的「金丝雀」关键词。
    # 必须是一个**一定搜得到用户**的词，而且不会撞上任何一条待触达线索。
    # 「小米」是汽车经销商场景里最稳的选择（小米SU7/小米汽车/小米之家…）。
    SEARCH_CANARY = "小米"

    # 探测结果的复用窗口（秒）。
    # 一次失败别马上又探一次——探针本身也是一次搜索，
    # 搜索次数本身就是被限流的资源。
    SEARCH_HEALTH_TTL = 300

    # 「接口被限流」这个结论**过期得更快**。
    #
    # 抖音的限流是概率性的：实测同一条线索连着搜两次，
    # 第一次成功、第二次就空了（2026-11-12）。也就是说它可能几十秒后就恢复，
    # 没必要为了一次限流就放弃 5 分钟的搜索。
    SEARCH_UNHEALTHY_TTL = 60

    def _health_ttl(self) -> int:
        """探针结论的有效期：正常的结论留久一点，被限流的结论过期快"""
        return (self.SEARCH_HEALTH_TTL
                if self._search_health_state == "ok"
                else self.SEARCH_UNHEALTHY_TTL)

    def _search_known_throttled(self) -> bool:
        """已知搜索接口此刻是废的（探针结论还在有效期内）

        用来在**搜索之前**就短路 —— 明知搜了也是白等 20~40 秒，
        不如直接告诉 worker「搜索被限流了」。

        ⚠ 只有**真限流**才短路。
        「搜索动作没跑起来」（not_run）不算限流 —— 实测它 90 秒后就自己好了，
        当成限流去退避纯属白白浪费一轮触达。
        """
        if self._search_health_state != "throttled" or not self._search_health_at:
            return False
        return (time.time() - self._search_health_at) < self.SEARCH_UNHEALTHY_TTL

    def _probe_search_health(self, force: bool = False) -> bool:
        """探测搜索接口是不是还活着（返回 True=接口正常）

        为什么需要探针（2026-11-12 用户反馈的关键）：
        「搜某人 → 返回 0 个用户」有两种完全不同的含义，从单次搜索里**分不出来**：

        a) 这个抖音号真的不存在（改名/注销了）→ 正常业务结果，跳过就行
        b) 搜索接口被限流了，一个用户都吐不出来 → 真故障，该停手

        抖音被限流时**不报错、不弹提示**，就是静默给一个空的 user_list。
        所以之前两种情况混在一起，分不清「这批人都失效了」还是「接口坏了」。

        解法：再搜一个**一定搜得到**的词（金丝雀）。
          · 金丝雀能搜到        → 接口是好的 → 目标不在结果里 → LeadNotFound（跳过）
          · 金丝雀回了个空列表  → **真限流** → SearchUnavailable（停手）
          · 金丝雀压根没搜起来  → **不是限流**（我们自己没做成）→ SearchNotReady

        ⚠️ 最后这一档是 2026-11-13 补的（现场证据）：
          12:36:58 判「搜索接口被限流」（探针搜「小米」也空）
          12:38:31 同样的搜索 **16.7 秒就成功了**
        抖音的限流窗口活不过 90 秒，把它当铁证 →
        白等 90~120 秒慢档 + 线索退回队列 + 少触达一批人。

        ⚠️ 探针结果要缓存：探针自己也是一次搜索，
        每条搜不到的线索都探一次 = 搜索次数翻倍 = 更快撞上限流。
        """
        if not force and (time.time() - self._search_health_at) < self._health_ttl():
            return self._search_health_state == "ok"
        canary = self.SEARCH_CANARY
        ev: dict = {}
        try:
            data = self._search(canary, expect_hit=False, evidence=ev)
            users = self._extract_users(data)
            healthy = bool(users)
        except RiskControl:
            # 探针也撞上「要验证」→ 那是**要人过验证码**，
            # 不是「接口坏了」。往上抛，走人工验证那条路。
            raise
        except Exception as e:
            self.log(f"  ⚠️ 探测搜索接口失败：{str(e).splitlines()[0][:80]}")
            healthy = False
            ev = {}
        self._search_health_at = time.time()
        if healthy:
            self._search_health_state = "ok"
            self._search_health_reason = ""
            self.log(f"  🔎 探测：搜「{canary}」能搜到 {len(users)} 个用户 → 搜索接口正常")
        elif ev.get("user_hits"):
            # 抖音给了用户列表响应，只是里面是空的 → **真限流**
            self._search_health_state = "throttled"
            self._search_health_reason = "throttled"
            self.log(f"  🔎 探测：搜「{canary}」返回了**空的用户列表** → 搜索接口被限流了")
        else:
            # 一个用户列表响应都没抓到 → **不是限流**，是搜索动作没跑起来
            self._search_health_state = "not_run"
            self._search_health_reason = "not_run"
            self.log(f"  🔎 探测：搜「{canary}」**压根没发起搜索请求**"
                     f"（不是限流，是搜索动作没跑起来）")
        return healthy

    def resolve(self, unique_id: str, nickname: str | None = None) -> dict | None:
        """抖音号/短 ID → {sec_uid, nickname, unique_id, aweme_count, signature}。

        搜不到抖音号时（改名/只填了昵称/号本身失效），用表格里的昵称再试一次，
        但**认人必须靠抖音号**——昵称只能用来扩大搜索池。
        （详见 ``_resolve_once`` 里那段注释。）
        """
        dy_id = str(unique_id or "").strip().lstrip("@")
        info = self._resolve_once(dy_id)
        if info:
            return info

        nick = self._clean_nickname(nickname)
        if not nick:
            return None
        self.log(f"  ↪ 抖音号没搜到，改用昵称再搜一次：{nick}")
        info = self._resolve_once(nick, by_nickname=True, want_dy=dy_id)
        if info:
            return info

        # 两条路都没找到 → 默认**就到这里**（2026-11-13 用户拍板砍掉第三次搜索）
        #
        # 第三次就是「把第 1 次原样重做一遍」，只为了对付抖音的概率性。
        # 实测当天它触发 2 次，**0 次**救回过人，每次却要赔上 20~40 秒
        # （抖音的用户列表接口自己就要 20 秒）。
        # 而搜不到的人会被直接跳过（终态），下一轮不会再碰他 ——
        # 真需要再给他一次机会，人工在飞书里改回「待触达」即可。
        #
        # （抖音的概率性是**跨轮**的：同一个号 18:36 搜不到、18:50 搜得到。
        #  那是「下一轮再试」能救的场景，不是「同一轮里 20 秒后再试」。）
        #
        # 想打开：配置 search_retry=True。
        if self._search_retry_enabled():
            self.log("  ↪ 昵称也没搜到，用抖音号再搜一次（抖音搜索结果不稳定）")
            return self._resolve_once(dy_id)
        return None

    # 抖音的昵称字段本身可能就是**截断显示**的（"测试昵称C…"）。
    _NICK_ELLIPSIS = ("...", "…", "..")

    @classmethod
    def _clean_nickname(cls, nickname: str | None) -> str:
        """把昵称末尾的省略号去掉

        为什么（2026-11-12 实测）：
        抖音给的是**截断昵称**（"测试昵称C…"，3 个字符）。
        拿它去搜索等于搜「测试昵称C…」这个带省略号的词 —— 永远搜不到，
        实测就是这么被判成「这个人搜不到」的。
        去掉省略号后搜「测试昵称C」，抖音的模糊匹配能命中「测试昵称C在迁徙」。

        ⚠ 但去掉省略号之后，昵称**不再唯一**——
        不同的人会撞同一个截断昵称。所以昵称只能用来「扩大搜索池」，
        认人还得靠抖音号（见 ``_resolve_once``）。
        """
        s = str(nickname or "").strip()
        changed = True
        while changed:
            changed = False
            for tail in cls._NICK_ELLIPSIS:
                if s.endswith(tail):
                    s = s[: -len(tail)].strip()
                    changed = True
        return s

    def _search_retry_enabled(self) -> bool:
        """抖音号搜索失败后要不要重试一次（抖音的结果是概率性的）"""
        try:
            from ..config import get_config

            return bool(getattr(get_config().outreach, "search_retry", True))
        except Exception:
            return True

    def _resolve_once(self, unique_id: str, by_nickname: bool = False,
                      want_dy: str = "") -> dict | None:
        self.ensure_login()
        q = str(unique_id or "").strip().lstrip("@")
        if not q:
            return None
        # ---- 已知接口此刻是废的 → 别再搜一次 ----
        #
        # 抖音搜索被限流时，**一次搜索要白等 20~40 秒**（实测响应要 20 秒，
        # 而被限流时可能连响应都不给）。
        # 探针的结论已经在缓存里了，就别明知是白等还去搜 ——
        # 直接告诉 worker「搜索被限流」，让它按该停手的方式停手。
        if self._search_known_throttled():
            raise SearchUnavailable(
                f"搜索接口被限流（探针结论还在有效期内，这次不搜了）：{q}"
            )
        self.log(f"  搜索：{q}")
        # 传目标抖音号 → 第一页没命中就往下翻页找
        # （抖音一次只给 6~10 个人，目标常常在第 2、3 页；
        #   实测 999999111 在 cursor=30 那页才出现）
        want = [want_dy] if (by_nickname and want_dy) else [q]
        data = self._search(q, want_ids=want)
        users = self._extract_users(data)
        # 留着这一页的用户，worker 会顺手把 sec_uid 存下来
        # （抖音一次搜索返回一页十几个用户，每个都带 sec_uid，
        #   存下来后面那些线索就不用再搜了）
        self.last_search_users = users
        text = self._body_text()
        if not users and "登录后即可搜索" in text:
            raise NotLoggedIn("搜索需要登录：页面上是「登录后即可搜索」")
        self.check_risk()

        if not users:
            # 一个用户都没有 → 先探一下接口死活，再决定是「人不在」还是「接口坏了」
            #
            # 这一步是本轮最关键的区分（2026-11-12）：
            # 抖音 web 端搜索被限流时**不报错**，就是给你一个空的 user_list。
            # 不探一下就会把「接口被限流」误当成「这些人都失效了」，
            # 然后一路空转下去；反过来把真失效的号当成限流，
            # 也会停错手、发错通知。
            healthy = self._probe_search_health()
            if not healthy:
                # ⚠️ 探针的结论要**按证据**分两种（2026-11-13）：
                #   throttled = 抖音回话了、用户列表是空的 → **真限流**
                #   not_run   = 压根没抓到用户列表响应 → 搜索动作没跑起来，
                #               这跟限流无关（实测 90 秒后同样的搜索就成功了）
                # 以前两种都抛 SearchUnavailable → 切慢档 90~120 秒、
                # 线索退回队列，白白少触达一批人。
                if self._search_health_state == "not_run":
                    raise SearchNotReady(
                        f"搜索动作没跑起来（页面没发起搜索请求）：搜「{q}」"
                    )
                raise SearchUnavailable(
                    f"搜索接口返回空（疑似被抖音限流）：搜「{q}」一个用户都没返回，"
                    f"探针搜「{self.SEARCH_CANARY}」同样为空"
                )
            # 接口是好的 → 目标真的不在结果里
            if by_nickname:
                self.log(f"  ⚠️ 昵称也没搜到：{q}")
            else:
                self.log(f"  ⚠️ 没搜到抖音号 {q}（搜索接口正常，就是没有这个人）")
            return None

        ql = q.lower()
        hit_user = None

        def _ids_of(u: dict) -> set[str]:
            """这个人的抖音号（unique_id 是自定义号，short_id 是自动号，两个都算）"""
            return {str(u.get("unique_id") or "").lower(),
                    str(u.get("short_id") or "").lower()}

        # 1) 直接按搜索词匹配抖音号（抖音号搜索走这条路）
        for u in users:
            if ql and ql in _ids_of(u):
                hit_user = u
                break

        # 2) 昵称搜索：搜索词是昵称，但**认人得靠抖音号**
        #
        # 为什么不能只认昵称（2026-11-12 实测）：
        # 抖音给的是**截断昵称**（"测试昵称C…"，3 个字符），不同的人会撞同一个昵称。
        # 实测搜「测试昵称C…」返回了一个 unique_id=999999112 的人，
        # 而我们要找的是 unique_id=999999106 —— **认错人了**。
        # 认错人 = 拿客户的号给陌生人发广告，比跳过还糟。
        if not hit_user and by_nickname:
            want = str(want_dy or "").strip().lower()
            if want:
                for u in users:
                    if want in _ids_of(u):
                        hit_user = u
                        break
                if not hit_user:
                    self.log(
                        f"  ⚠️ 昵称搜到 {len(users)} 个候选，"
                        f"但没有一个的抖音号对得上 {want_dy}"
                        f"（不乱认人，跳过）"
                    )
            else:
                # 没有抖音号可对（纯昵称线索），只能认昵称
                for u in users:
                    if str(u.get("nickname") or "").strip() == q:
                        hit_user = u
                        break
        if not hit_user:
            if by_nickname:
                self.log(f"  ⚠️ 昵称也没搜到：{q}")
            else:
                self.log(f"  ⚠️ 没搜到抖音号 {q}"
                         + (f"（共 {len(users)} 个候选，均不匹配）" if users else "（搜索无用户结果）"))
            return None
        if not hit_user.get("sec_uid"):
            self.log("  ⚠️ 搜到用户但没有 sec_uid，跳过")
            return None
        # 昵称搜索命中时，务必记一下到底是靠哪个号对上的——
        # 事后翻日志要能确认「认的人是不是那个人」。
        if by_nickname and want_dy:
            self.log(
                f"  ✓ 昵称搜索里找到抖音号对得上的人："
                f"{hit_user.get('unique_id') or hit_user.get('short_id')}"
            )
        return {
            "sec_uid": hit_user.get("sec_uid"),
            "nickname": hit_user.get("nickname"),
            "unique_id": hit_user.get("unique_id") or hit_user.get("short_id"),
            "signature": hit_user.get("signature"),
            "aweme_count": hit_user.get("aweme_count"),
        }

    def resolve_by_sec_uid(self, sec_uid: str) -> dict | None:
        """已知 sec_uid → 直接开主页（**跳过搜索**）

        为什么值得单独一条路（2026-11-12）：
        抖音 web 端搜索接口会**静默限流**——不报错、不提示，
        就是给你一个空的 user_list（实测 status_code=0、cursor=10、user_list=[]）。
        但主页 ``/user/{sec_uid}`` 一点都不受影响。

        所以「记住上次定位到的 sec_uid」价值很大：
          · 少一次搜索 = 少一次被限流的机会
          · 搜索被限流时，这条线索照样能触达

        顺带把主页作品一起抓了（下面挑作品就不用再开一次页面）。
        """
        sec_uid = str(sec_uid or "").strip()
        if not sec_uid:
            return None
        self._mark_step(f"定位用户 {sec_uid[:20]}")
        self.ensure_login()
        self.log(f"  已有 sec_uid，跳过搜索，直接开主页：{sec_uid[:20]}…")

        # ⚠ 先确认会话是不是好的（2026-11-27 加）
        #
        # 降级时主页会被换成「用户不存在」的壳页 →
        # 老代码当成「这个号没了」→ 线索记 not_found → 累计 3 次判死。
        # 先拿对照账号（自家门店号）看一眼：我们瞎了还是他真没了。
        if not self._control_renders():
            raise SessionDegraded(
                "抖音把整个会话降级了（对照账号也打不开，主页被换成「用户不存在」的壳页）"
                "—— 这条退回队列等会话恢复，不能当成「这个抖音号没了」",
                diag="session",
            )

        def _check_alive() -> None:
            """主页一打开就判一下账号还在不在

            早点抛出去，别白等十几秒的接口超时。

            ⚠「用户不存在」**不能直接当结论**（2026-11-27/28 两轮实测）：
              抖音把主页模块加载失败时，页面会变成一个壳：
              标题还是对的（"悲伤Kitty猫的抖音"），正文只剩站点框架，
              末尾还挂着「用户不存在」—— **账号好好的，是我们没加载出来**。
              老代码看到这句话就判「账号没了」→ 线索记 not_found →
              累计 3 次就判 skipped **终态** → 真客户被冤死。

              判据按可信度排（2026-11-28 实测整理）：
              ① **资料 API 能拿到这个人** → 账号确实在 → 页面没渲染出来
                 → 退回队列，不判死（接口不依赖页面渲染，是权威的）
              ② **对照账号（自家门店号）也打不开** → 整个会话被降级
                 → 退回队列，不判死
              ③ 都不成立 → 他才是真没了 → 判 not_found（留给人工）
            """
            body = self._body_text()
            if any(w in body for w in ("该用户已注销", "账号已注销", "用户不存在",
                                       "作品不存在", "暂时无法查看")):
                info = self._profile_info(sec_uid)
                if info and (info.get("nickname") or info.get("unique_id")):
                    raise SessionDegraded(
                        "主页显示「用户不存在」，但**资料接口说这个人还在**"
                        f"（昵称「{info.get('nickname') or '（空）'}」）"
                        "—— 是主页没渲染出来，不是账号没了；"
                        "这条退回队列，不判死",
                        diag="session",
                    )
                if not self._control_renders(max_age=0.0):
                    raise SessionDegraded(
                        "抖音把整个会话降级了（主页被换成「用户不存在」的壳页，"
                        "对照账号同样打不开）"
                        "—— 这条退回队列等会话恢复，不能当成「这个抖音号没了」",
                        diag="session",
                    )
                raise LeadNotFound("抖音号已失效（主页提示用户不存在/已注销）")

        works = self._fetch_works_page(sec_uid, after_open=_check_alive)
        # 存进缓存：下面挑作品时直接用，不用再开一次主页
        self._works_cache[sec_uid] = works
        nickname = ""
        aweme_count = None
        for w in works:
            if not nickname and w.get("author_nickname"):
                nickname = w["author_nickname"]
            if aweme_count is None and w.get("author_aweme_count") is not None:
                aweme_count = w["author_aweme_count"]
        # 个人简介：这条快路径**不搜索**，所以手上没有简介，得单独去取
        signature = ""
        pinfo = self._profile_info(sec_uid)
        if pinfo:
            signature = pinfo.get("signature") or ""
            if not nickname:
                nickname = pinfo.get("nickname") or ""
            # 作品接口的 author 里**没有** aweme_count（实测那个字段压根不在），
            # 所以这条快路径的作品数一直是 None，日志里显示「作品 None 条」。
            # 拿老接口的补上——只认正的，0 不采信（宁可 None 也不要误判成「没作品」
            # 而错杀一个其实有作品的人）。
            if aweme_count is None and (pinfo.get("aweme_count") or 0) > 0:
                aweme_count = pinfo["aweme_count"]
        if not signature:
            # 老接口调不通 → 退到主页 DOM（那份是截断的，好歹能捞到没被吃掉的）
            signature = self._read_profile_signature_dom()
        return {
            "sec_uid": sec_uid,
            "nickname": nickname,
            "unique_id": "",
            "signature": signature,
            "aweme_count": aweme_count,
        }

    # 抖音的**老** web 接口：拿用户资料（含完整个人简介）
    #
    # 为什么不用主页 DOM（2026-11-13 实测）：
    #   DOM 里那份简介被平台**截断 + 掩码**了 ——
    #   同一个号，DOM 是「…171专业000施工...」（末尾省略号），
    #   这个接口给的是「…171专业000施工52👍🏻222」（完整原文）。
    #   号码被吃掉的话，这个功能就白做了。
    #
    # 为什么不用新接口（/aweme/v1/web/user/profile/other/）：
    #   它要 a_bogus 签名，没签直接回 {"status_code":0,"status_msg":"blocked"}。
    #   老接口不要签名，实测连着调 25 条 0 失败、每次 0.2 秒左右。
    _OLD_USER_INFO_API = (
        "https://www.iesdouyin.com/web/api/v2/user/info/"
        "?sec_uid={sec}&aid=1128&_signature=_02B4Z6wo00f01"
    )

    def _profile_info(self, sec_uid: str) -> dict | None:
        """带缓存的资料查询（同一轮别重复打这个接口）

        为什么要缓存：判定「账号是不是真没了」要用它，
        而取简介也要用它 —— 不缓存的话一条线索打两次。
        """
        key = str(sec_uid or "").strip()
        if key in self._profile_cache:
            return self._profile_cache[key]
        try:
            info = self.fetch_profile_info(key)
        except Exception:
            info = None
        self._profile_cache[key] = info
        return info

    def fetch_profile_info(self, sec_uid: str) -> dict | None:
        """拿用户资料：昵称 / **完整个人简介** / 抖音号 / 作品数

        为什么必须单独去取（2026-11-13 实测）：
        - 作品接口（``/aweme/v1/web/aweme/post/``）的 ``author`` 里
          **没有简介字段**：实测 author 只有 nickname / sec_uid / uid 等，
          ``signature_extra`` 和 ``profile_signature_components`` 都是 null。
        - 主页 DOM 里那份是**截断**的（见上面那个常量上面的注释）。
        - 搜索路径倒是能拿到完整简介（搜索响应 ``user_list[].user_info.signature``，
          跟这个接口给的**一模一样**），但「已知 sec_uid 直接开主页」这条快路径
          根本不搜索 → 手上没有简介。

        拿不到就返回 None，**不抛异常**：
        简介只是补充信息，拿不到不该让整条线索的触达失败。
        """
        sec_uid = str(sec_uid or "").strip()
        if not sec_uid:
            return None
        try:
            resp = self.page.request.get(
                self._OLD_USER_INFO_API.format(sec=sec_uid), timeout=20000)
            text = resp.text()
            if not text or not text.strip():
                # ⚠ HTTP 200 但**空 body** —— 这是抖音的静默限流，
                #   不是报错（跟搜索接口「返回空 user_list」一个性质）。
                #   实测 2026-11-14：连续扫 225 条之后，这个接口就开始返空，
                #   隔一段时间才恢复。所以扫多了要歇，别硬扫。
                self.log("  （取个人简介失败：接口返回空，多半是被限流了，歇一会儿再试）")
                return None
            j = json.loads(text)
        except Exception as e:
            self.log(f"  （取个人简介失败：{str(e)[:60]}）")
            return None
        u = j.get("user_info") or j.get("user") or {}
        if not isinstance(u, dict) or not u:
            return None
        return {
            "sec_uid": u.get("sec_uid") or sec_uid,
            "nickname": (u.get("nickname") or "").strip(),
            "unique_id": u.get("unique_id") or u.get("short_id") or "",
            "signature": (u.get("signature") or "").strip(),
            "aweme_count": u.get("aweme_count"),
        }

    def _read_profile_signature_dom(self) -> str:
        """从主页 DOM 里读个人简介（**兜底**用）

        为什么不把它当主路径：抖音在这份 DOM 里**截断 + 掩码**了简介，
        号码基本读不出来。只有老接口调不通时才用它，
        好歹能捞到没被吃掉的微信 / QQ。
        """
        try:
            txt = self._eval(
                """() => {
                  const box = document.querySelector('[data-e2e="user-info"]');
                  if (!box || !box.lastElementChild) return '';
                  let t = (box.lastElementChild.innerText || '').trim();
                  t = t.replace(/\\s*更多\\s*$/, '');
                  return t.trim();
                }"""
            ) or ""
        except Exception:
            return ""
        return str(txt).strip()

    @staticmethod
    def _extract_users(data: list[dict]) -> list[dict]:
        """把各种形状里的用户抽出来。实测 stream 里是
        {"data":[{"type":4,"user_list":[{"user_info":{...}}]}]}。"""
        users: list[dict] = []

        def take(bucket) -> None:
            for u in (bucket or []):
                if isinstance(u, dict):
                    info = u.get("user_info") if isinstance(u.get("user_info"), dict) else u
                    if isinstance(info, dict) and info.get("sec_uid"):
                        users.append(info)

        for j in data:
            if not isinstance(j, dict):
                continue
            take(j.get("user_list"))
            for it in (j.get("data") or []):
                if not isinstance(it, dict):
                    continue
                take(it.get("user_list"))
                info = it.get("user_info") or it.get("user")
                if isinstance(info, dict) and info.get("sec_uid"):
                    users.append(info)
        # 同一用户可能被多段响应重复返回
        seen, uniq = set(), []
        for u in users:
            if u.get("sec_uid") not in seen:
                seen.add(u.get("sec_uid"))
                uniq.append(u)
        return uniq

    # ------------------------------------------------------------ 拉作品列表
    def fetch_works(self, sec_uid: str, limit: int = 20) -> list[dict]:
        """拉某人主页的作品列表。

        如果 ``resolve_by_sec_uid`` 已经开过这个主页，作品是现成的，直接用
        （省一次页面加载）。否则走主路径：页面自己会调
        /aweme/v1/web/aweme/post/，监听响应拿 aweme_list；
        兜底：接口没出来/为空时，从主页 DOM 的 /video/ 链接里捡
        （必须过滤掉 source=Baiduspider 这类 SEO / 推荐位的噪音链接）。
        """
        cached = self._works_cache.get(sec_uid)
        if cached is not None:
            return cached[:limit]
        works = self._fetch_works_page(sec_uid)
        self._works_cache[sec_uid] = works
        return works[:limit]

    def _fetch_works_page(self, sec_uid: str, after_open=None) -> list[dict]:
        """真的去开一次主页抓作品（``fetch_works`` 的底层实现）

        ``after_open``：页面打开后立刻执行的回调（用来判断账号还在不在），
        在里面抛异常可以**提前中断**，省掉等接口的十几秒。
        """
        self._mark_step(f"抓作品列表 {sec_uid[:20]}")
        self.ensure_login()
        url = f"{DOUYIN}/user/{sec_uid}"

        def do_open() -> None:
            self._goto(url)
            self.page.wait_for_timeout(700)
            if after_open:
                after_open()
            # 主页作品是懒加载的，滚一下能让接口早点发
            try:
                self.page.mouse.wheel(0, 1400)
            except Exception:
                pass

        # ⚠ evidence 用来判「抓不到」还是「真没有」（2026-11-26 加）
        #
        # 抖音把作品接口静默降级时，页面自己发的请求回到 **HTTP 200 + 0 字节**：
        #   · 没命中任何响应      → 压根没跑起来
        #   · 命中了但响应体是空  → 被降级（empty_bodies > 0）
        #   · 命中了且是合法 JSON → **可信**（哪怕 aweme_list 是空数组 = 真没作品）
        ev1: dict = {}
        data = self._capture(
            "/aweme/v1/web/aweme/post/",
            do_open,
            timeout=15000,
            expect=lambda j: bool(j.get("aweme_list")),
            # ⚠ settle 是「响应到了之后再多等一会儿，把迟到的响应也捞进来」。
            #   原来 2000ms —— 每条线索白等 2 秒。
            #   作品列表是一次性返回的，等 800ms 足够。
            settle=800,
            evidence=ev1,
        )
        ev2: dict = {}
        if not any((j.get("aweme_list") or []) for j in data):
            # 再滚一次给它机会（有的号挂载慢）
            data += self._capture(
                "/aweme/v1/web/aweme/post/",
                lambda: self._guarded('滚动页面', self.page.mouse.wheel, 0, 1800),
                timeout=6000,
                expect=lambda j: bool(j.get("aweme_list")),
                settle=600,
                evidence=ev2,
            )
        # **可信** = 拿到了带 aweme_list 字段的合法 JSON（哪怕是空数组）
        trusted = any(isinstance(j, dict) and "aweme_list" in j for j in data)
        hits = int(ev1.get("hits", 0)) + int(ev2.get("hits", 0))
        empties = int(ev1.get("empty_bodies", 0)) + int(ev2.get("empty_bodies", 0))
        statuses = list(ev1.get("statuses") or []) + list(ev2.get("statuses") or [])
        self.check_risk()
        works: list[dict] = []
        for j in data:
            for a in (j.get("aweme_list") or []):
                try:
                    author = a.get("author") or {}
                    works.append({
                        "aweme_id": a.get("aweme_id"),
                        "desc": (a.get("desc") or "").strip(),
                        "create_time": a.get("create_time") or 0,
                        "is_top": bool(a.get("is_top")),
                        "digg": (a.get("statistics") or {}).get("digg_count"),
                        "comment": (a.get("statistics") or {}).get("comment_count"),
                        "duration": (a.get("video") or {}).get("duration"),
                        "type": a.get("aweme_type"),
                        # 作者昵称 / 作品总数：已知 sec_uid 直接开主页时，
                        # 就靠这两个字段把「定位到谁」补齐（不用再搜一次）
                        "author_nickname": (author.get("nickname") or "").strip(),
                        "author_aweme_count": author.get("aweme_count"),
                    })
                except Exception:
                    continue
        # 去重 + 按时间倒序（置顶的排在时间序列里，不特殊对待）
        seen, uniq = set(), []
        for w in works:
            if w["aweme_id"] and w["aweme_id"] not in seen:
                seen.add(w["aweme_id"])
                uniq.append(w)
        uniq.sort(key=lambda x: x.get("create_time") or 0, reverse=True)
        if uniq:
            self.last_works_fetch = {
                "status": "ok",
                "detail": f"接口拿到 {len(uniq)} 条（命中 {hits} 次，状态 {statuses}）",
            }
            return uniq

        # ---- DOM 兜底（接口空 / 没捕获到）----
        # 只认主页自己的作品网格：div[data-e2e="user-post-list"] 里的 ul[scroll-list] > li > a。
        # 页脚有一堆 source=Baiduspider 的推荐视频，绝不能拿来发评论（那是别人的作品）。
        dom: list[dict] = []
        try:
            rows = self._eval(
                """() => {
                  const out = [];
                  const box = document.querySelector('[data-e2e="user-post-list"]')
                          || document.querySelector('ul[scroll-list]');
                  if (!box) return out;
                  for (const a of box.querySelectorAll('a[href*="/video/"]')) {
                    const href = a.getAttribute('href') || '';
                    const aid = href.split('/video/')[1] ? href.split('/video/')[1].split('?')[0] : '';
                    const txt = (a.innerText || '').trim().split('\\n').filter(Boolean);
                    if (aid) out.push([aid, txt.length ? txt[txt.length - 1].slice(0, 80) : '']);
                  }
                  return out;
                }"""
            ) or []
        except Exception:
            rows = []
        seen2 = set()
        for aid, desc in rows:
            if aid and aid.isdigit() and aid not in seen2:
                seen2.add(aid)
                dom.append({"aweme_id": aid, "desc": desc or "", "create_time": 0})
        if dom:
            self.log(f"  接口没给作品，从作品网格拿到 {len(dom)} 个")
            self.last_works_fetch = {
                "status": "ok",
                "detail": f"DOM 兜底拿到 {len(dom)} 条（接口命中 {hits} 次，空响应 {empties} 次）",
            }
            return dom

        # ---- 到这里：作品列表是空的 ----
        #
        # 必须分清三种「空」（2026-11-26 / 11-28 两次修的真 bug）：
        #   trusted=True    → 接口正常返回、aweme_list 就是空数组 → **这个人确实没作品**
        #   really_empty=True → **资料接口说作品数是 0** → 也是真没作品
        #                      （抖音对 0 作品的号**压根不发**这个请求，
        #                        所以「一次都没命中」不能一律当成抓不到）
        #   其它            → 接口 200 但响应体是空的 / 压根没响应 / 页面没渲染
        #                      → **我们抓不到**，不是「他没作品」
        # 后者以前被当成「没作品」→ 改发私信 + 永久标记 no_works，
        # 于是有作品的人被私信消耗掉、再也不会留言（543 条误判）。
        really_empty = False
        session_broken = False
        if not trusted:
            # 判据：**资料接口的作品数**（老 web API，不依赖页面渲染，是权威的）
            # 2026-11-28 实测：悲伤Kitty猫 aweme_count=0 → 页面确实没发作品请求
            #                  天令 aweme_count=3 → 页面正常发了，抓到 3 条
            #
            # ⚠ 要**两个信号一起**才算「真没作品」：
            #   ① 资料接口说作品数是 0（账号存在、确实没有作品）
            #   ② 会话是好的（对照账号能正常渲染 → 不是我们瞎了）
            #   少任何一个都不下结论 —— 宁可退回队列，也别误发私信。
            _pinfo = self._profile_info(sec_uid)
            session_broken = self._session_broken()
            if (_pinfo and int(_pinfo.get("aweme_count") or 0) == 0
                    and not session_broken):
                really_empty = True
                self.log("  ℹ️ 资料接口说这个人作品数是 0、会话也正常 → "
                         "**他确实没有作品**（抖音对没作品的号不会发作品请求）")
        self.last_works_fetch = {
            "status": "empty" if (trusted or really_empty) else "failed",
            # 证据要**结构化**地留下来（2026-11-27 加）：
            # 光有一句 detail 不够，外层要按证据说不同的诊断。
            #
            # ⚠ 判「会话降级」还是「这条接口没响应」，**依据是对照账号**，
            #   不是 hits（2026-11-28 实测纠正）：
            #     会话被降级 → 主页变成「用户不存在」壳页 → 页面连请求都不发
            #     但 hits=0 **也可能**是会话完全正常、只是作品这条路没响应
            #     （实测：对照账号渲染正常、目标主页昵称也拿到了，
            #       但作品 XHR 一次都没发出来 → 还是 hits=0）
            #   所以拿对照账号（自家门店号）看一眼才知道是哪一种。
            "hits": hits,
            "empties": empties,
            "diag": ("session" if (not trusted and not really_empty and session_broken)
                     else ("endpoint" if (not trusted and not really_empty) else "")),
            "detail": (
                "接口说就是没有" if trusted else
                ("资料接口说作品数是 0（抖音对没作品的号不发这个请求）"
                 if really_empty else
                 f"接口命中 {hits} 次（空响应体 {empties} 次，状态 {statuses}），"
                 "响应体是空的/压根没响应 —— 抓不到，不是没有")
            ),
        }
        if not trusted and not really_empty:
            self.log(
                f"  ⚠️ 作品列表**抓不到**（接口命中 {hits} 次，空响应体 {empties} 次）"
                "—— 这不是「这个人没作品」，退回队列等通道恢复"
            )
        return []

    # ------------------------------------------------------------ 发留言
    def _scan_input(self):
        """页面上已经存在的可编辑评论框（Draft.js 版或 textarea 版）。"""
        loc = self.page.locator(
            '[data-e2e="comment-input"] [contenteditable="true"], '
            '.DraftEditor-root [contenteditable="true"], '
            '[class*="comment-input"] [contenteditable="true"], '
            '[contenteditable="true"], textarea'
        )
        try:
            n = min(loc.count(), 8)
        except Exception:
            return None
        for i in range(n):
            el = loc.nth(i)
            try:
                if el.is_visible():
                    return el
            except Exception:
                continue
        return None

    def _wait_comment_ready(self, timeout: int = 14000) -> bool:
        """等评论区渲染出来（兼容 /video/ → /note/ 的跳转与「加载中」占位）。

        注意：光等「元素出现」不够——/note/ 跳转过程中 eval 会抛
        Execution context destroyed，元素也可能来自上一页的残留。
        所以要求 URL 连续两次不变 + 正文不再是「加载中」+ 评论区节点存在。
        """
        deadline = time.time() + timeout / 1000
        last_url = ""
        stable = 0
        while time.time() < deadline:
            try:
                cur = self.page.url
                ok = self._eval(
                    """() => {
                        const body = (document.body.innerText || '');
                        const loading = body.includes('加载中') && body.length < 400;
                        const n = document.querySelectorAll(
                          '[class*="comment-input"], .comment-mainContent, [data-e2e="comment-list"]'
                        ).length;
                        return {loading, n};
                    }""")
                stable = stable + 1 if cur == last_url else 1
                last_url = cur
                if ok.get("n") and not ok.get("loading") and stable >= 2:
                    return True
            except Exception:
                stable = 0
            # ⚠ 轮询间隔 250ms（原来 700ms）：
            #   评论区通常 1~2 秒就挂出来，700ms 一轮意味着光等它就多花 0.5~1 秒。
            #   这里只是在轮询「好了没有」，不是模拟人的操作节奏，
            #   调快不影响「像不像真人」——真人感来自那些随机等待。
            self.page.wait_for_timeout(250)
        return False

    def _has_visible_comment_input(self) -> bool:
        try:
            return bool(self._eval(
                """() => {
                    const els = document.querySelectorAll('[class*="comment-input"]');
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 40 && r.height > 10) return true;
                    }
                    return false;
                }"""))
        except Exception:
            return False

    def _open_comment_panel(self) -> bool:
        """图文页/部分视频页的评论区是收起的，点右侧评论图标展开。"""
        for sel in ('[data-e2e="feed-comment-icon"]', '[data-e2e="comment-icon"]',
                    '[class*="commentIcon"]', '[class*="comment-icon"]'):
            try:
                loc = self.page.locator(sel)
                if not loc.count():
                    continue
                el = loc.first
                if not el.is_visible():
                    continue
                el.click()
                self.page.wait_for_timeout(random.randint(500, 900))
                self.log(f"  展开评论区：click:{sel}")
                return True
            except Exception:
                continue
        return False

    def _find_input(self):
        """找评论输入框。

        2026-11 实测：视频页默认只渲染一个「留下你的精彩评论吧」的占位条
        （div.comment-input-inner-container），必须先点它，Draft.js 编辑器
        （.DraftEditor-root [contenteditable="true"]）才会长出来。
        """
        # 实测坑：图文作品（/video/{id} 会 302 到 /note/{id}）默认把评论区收起来，
        # DOM 里元素存在但宽高都是 0（is_visible=false），必须先点右侧评论图标展开。
        if self._scan_input() is None and not self._has_visible_comment_input():
            self._open_comment_panel()
        # 视频页/图文页的评论区渲染时机差很多（刚开浏览器时更慢），给 16 秒预算反复找。
        deadline = time.time() + 16
        tries = 0
        while time.time() < deadline:
            tries += 1
            el = self._scan_input()
            if el is not None:
                return el, "existing"
            # 每 3 轮再点一次评论图标：首屏没渲染完时第一次点多半点空
            if tries % 3 == 1:
                self._open_comment_panel()
            for sel in (".comment-input-inner-container", '[class*="comment-input-container"]',
                        '[class*="comment-input"]'):
                try:
                    loc = self.page.locator(sel)
                    if not loc.count():
                        continue
                    box = loc.first
                    if not box.is_visible():
                        continue
                    box.click()
                    self.page.wait_for_timeout(random.randint(350, 650))
                    el = self._scan_input()
                    if el is not None:
                        return el, f"click:{sel}"
                except Exception:
                    continue
            if time.time() < deadline:
                self.page.wait_for_timeout(random.randint(600, 1000))
        return None, None

    def _send_button_point(self) -> list[float] | None:
        """发送键是个红色纸飞机图标（path fill=#FE2C55），没有文字，
        所以按坐标点它；找不到就返回 None（外面会退回按回车）。"""
        try:
            return self._eval(
                """() => {
                  const root = document.querySelector('.commentInput-right-ct')
                            || document.querySelector('[class*="comment-"]') || document;
                  for (const p of root.querySelectorAll('path')) {
                    if ((p.getAttribute('fill') || '').toUpperCase() !== '#FE2C55') continue;
                    let el = p;
                    for (let i = 0; i < 6 && el; i++) {
                      const r = el.getBoundingClientRect();
                      if (el.tagName !== 'svg' && el.tagName !== 'path'
                          && r.width >= 14 && r.height >= 14) {
                        return [r.x + r.width / 2, r.y + r.height / 2];
                      }
                      el = el.parentElement;
                    }
                  }
                  return null;
                }"""
            )
        except Exception:
            return None

    def _input_text(self, el=None) -> str:
        """实时读评论框里的内容。元素句柄在面板重渲染后会失效，所以每次重新查。"""
        try:
            return (self._eval(
                """() => {
                    const ed = document.querySelector('.DraftEditor-root [contenteditable="true"]')
                            || document.querySelector('[class*="comment-input"] [contenteditable="true"]')
                            || document.querySelector('.comment-input-inner-container [contenteditable="true"]');
                    return ed ? (ed.innerText || '') : '';
                }"""
            ) or "").strip()
        except Exception:
            try:
                return (el.inner_text() or "").strip() if el is not None else ""
            except Exception:
                return ""

    def post_comment(self, aweme_id: str, text: str) -> dict:
        """在指定作品下发一条评论。返回 {ok, status_code, msg, comment_id, shot}。"""
        self.ensure_login()
        url = f"{DOUYIN}/video/{aweme_id}"
        self.log(f"  打开视频：{aweme_id}")
        # 坑：/video/{id} 遇到图文作品会 302 到 /note/{id}，Playwright 会抛
        # net::ERR_ABORTED。这不是真的失败，页面其实在跳，等它落稳就行。
        for attempt in (1, 2):
            try:
                self._guarded('打开作品页',
                              self.page.goto, url,
                              wait_until="domcontentloaded", timeout=45000)
                break
            except Exception as e:
                msg = str(e).splitlines()[0][:70]
                if attempt == 2:
                    self.log(f"  （打开作品失败：{msg}）")
                    return {"ok": False, "status_code": -1, "msg": f"打不开作品页：{msg}"}
                self.log(f"  （页面跳转被打断：{msg}，等 2 秒重开）")
                self.page.wait_for_timeout(2000)
        # 图文作品会被 302 到 /note/{id}，正文先显示「加载中」，
        # 必须等评论区真的挂出来再动手，否则会误判「没找到评论输入框」。
        if not self._wait_comment_ready(timeout=16000):
            self.log("  （评论区没在 16 秒内挂出来，再刷新一次）")
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            self._wait_comment_ready(timeout=10000)
        self.page.wait_for_timeout(random.randint(300, 700))
        self.check_risk()

        body = self._body_text()
        if any(k in body for k in ("作品不存在", "内容不见了", "该作品已删除")):
            return {"ok": False, "status_code": -1, "msg": "作品不存在/已删除"}
        for kw in ("作者已关闭评论", "评论功能已关闭", "暂不支持评论", "该作品暂时无法评论"):
            if kw in body:
                return {"ok": False, "status_code": -1, "msg": kw}

        # 有些版本会弹「打开抖音APP」或登录浮层，先尝试关掉
        for sel in ('[data-e2e="modal-close"]', ".dy-account-close", 'div[class*="close"]'):
            try:
                loc = self.page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    loc.first.click(timeout=800)
                    break
            except Exception:
                pass

        el, how = self._find_input()
        if el is None:
            self._shot("no_input")
            return {"ok": False, "status_code": -1, "msg": "没找到评论输入框"}
        self.log(f"  评论框：{how}")

        try:
            el.click()
        except Exception:
            el.click(force=True)
        self.page.wait_for_timeout(random.randint(250, 600))
        # 输入（逐字敲，节奏像人）
        self.page.keyboard.type(text, delay=random.randint(25, 55))
        self.page.wait_for_timeout(random.randint(250, 600))
        # 输入框偶尔没抢到焦点，确认一下真进去了，没进去就整段插入
        entered = self._input_text(el)
        if not entered:
            try:
                el.click(force=True)
                self.page.keyboard.insert_text(text)
                self.page.wait_for_timeout(500)
            except Exception:
                pass

        def _click_send() -> str:
            """点发送键。优先级：真实元素 click > 坐标点 > 文字按钮 > 回车。
            只调用一次，绝不重复点（重复点会发出两条评论）。"""
            # ① 拿到红色纸飞机 svg 的可点祖先元素，直接 click 元素本身
            #    （比坐标稳：坐标会因面板动画/滚动而偏，元素 click 由浏览器自己算位置）
            try:
                handle = self.page.evaluate_handle(
                    """() => {
                      const root = document.querySelector('.commentInput-right-ct')
                                || document.querySelector('[class*="comment-input"]') || document;
                      for (const p of root.querySelectorAll('path')) {
                        if ((p.getAttribute('fill') || '').toUpperCase() !== '#FE2C55') continue;
                        let el = p;
                        for (let i = 0; i < 6 && el; i++) {
                          const r = el.getBoundingClientRect();
                          if (el.tagName !== 'svg' && el.tagName !== 'path'
                              && r.width >= 14 && r.height >= 14) return el;
                          el = el.parentElement;
                        }
                      }
                      return null;
                    }"""
                )
                box = handle.as_element()
                if box is not None:
                    box.click(force=True, timeout=3000)
                    return "element"
            except Exception as e:
                self.log(f"  （元素点击没成功：{str(e).splitlines()[0][:60]}）")
            # ② 退回坐标点
            pt = self._send_button_point()
            if pt:
                self.page.mouse.click(pt[0], pt[1])
                return "click"
            # ③ 文字按钮
            for btn_sel in ('button:has-text("发送")', '[class*="send"]'):
                try:
                    b = self.page.locator(btn_sel)
                    for i in range(min(b.count(), 4)):
                        if b.nth(i).is_visible() and b.nth(i).is_enabled():
                            b.nth(i).click()
                            return "button"
                except Exception:
                    continue
            # ④ 回车
            self.page.keyboard.press("Enter")
            return "enter"

        def send_once(use_enter: bool = False) -> str:
            """发一次，返回实际用的方式。绝不重复点同一个键（会发出两条）。"""
            if use_enter:
                self.page.keyboard.press("Enter")
                return "enter"
            how_used = _click_send()
            self.log(f"  发送方式：{how_used}")
            return how_used

        data: list = []
        for attempt in (1, 2):
            data = self._capture("/comment/publish", send_once, timeout=9000,
                                 expect=lambda j: "status_code" in j)
            if data:
                # 拿到明确回执就以回执为准，别被页面上的弹窗带偏
                break
            # 没有回执：先判断平台是不是要人工验证 / 限流。
            # （顺序很重要：以前这里先 check_risk，导致
            #   「抖音要求验证」的信号把「其实已发出去」的情况也误伤了。）
            self.check_risk()
            # 没有 publish 响应：先看这条评论是不是其实已经出现了
            if self._comment_appeared(text, timeout=4000):
                self.log("  ✓ 没抓到响应，但评论已出现在页面")
                return {"ok": True, "status_code": 0,
                        "msg": "未捕获响应，但评论已出现在页面", "verified": True}
            if not self._input_text():
                # 框空了但也没看见评论：可能在审核，当作「已发出但未确认」
                self.log("  ⚠️ 输入框已清空但评论尚未出现（可能在审核）")
                return {"ok": True, "status_code": 0, "unconfirmed": True,
                        "msg": "输入框已清空，评论暂未在页面出现（可能审核中）"}
            if attempt == 1:
                self.log("  ⚠️ 第一次点击没发出去，换回车再试一次")
                try:
                    el.click()
                except Exception:
                    pass
                self.page.wait_for_timeout(random.randint(300, 700))

        if not data:
            shot = self._shot("comment_unconfirmed")
            return {"ok": False, "status_code": -2,
                    "msg": "两次都没抓到发送响应，评论也没出现在页面", "shot": shot}

        status_code, msg, cid = 0, "", None
        for j in data:
            if "status_code" in j:
                status_code = j.get("status_code")
                msg = j.get("status_msg") or ""
                c = j.get("comment") or {}
                cid = c.get("cid") or c.get("comment_id")
                break
        ok = status_code == 0
        if not ok:
            # 被拒了：看看是不是「要人工验证」——那种情况人是可以解决的，
            # 必须叫人来，不能当成「发不出去」然后误判成账号限流。
            self.check_risk()
            shot = self._shot("comment_fail")
            return {"ok": False, "status_code": status_code, "msg": msg,
                    "comment_id": cid, "shot": shot}
        return {"ok": True, "status_code": status_code, "msg": msg, "comment_id": cid}

    def _comment_appeared(self, text: str, timeout: float = 8000) -> bool:
        """在页面/评论区里找刚发出的那段文字，找到才算真发出去。"""
        key = (text or "").strip()
        if not key:
            return False
        probe = key[:14]
        step = 500
        waited = 0.0
        while waited <= timeout:
            try:
                hit = self._eval(
                    """(probe) => {
                        // ⚠️ 不能拿 document.body.innerText 判断：刚敲进去的文字还在输入框里，
                        // 会恒判「已出现」。只看评论区容器，并扣掉编辑器里的文字。
                        const ed = document.querySelector('.DraftEditor-root [contenteditable="true"]');
                        const edText = ed ? (ed.innerText || '') : '';
                        const box = document.querySelector('[data-e2e="comment-list"], .comment-mainContent, div[class*="commentList"], div[class*="comment-mainContent"]');
                        let t = box ? (box.innerText || '') : (document.body.innerText || '');
                        if (!box && edText) t = t.split(edText).join('');
                        if (t.includes(probe)) return true;
                        for (const n of document.querySelectorAll('[class*="commentItem"], [data-e2e="comment-item"]')) {
                            if ((n.innerText || '').includes(probe)) return true;
                        }
                        return false;
                    }""", probe)
                if hit:
                    return True
            except Exception:
                pass
            self.page.wait_for_timeout(step)
            waited += step
        return False

    def check_comment(self, aweme_id: str, text: str, nickname: str | None = None,
                      scrolls: int = 6) -> dict:
        """回查：这条评论到底有没有出现在评论区里。

        「点完发送没报错」≠「评论真的存在」——抖音会静默过滤营销话术。
        做法和人工核对一样：打开视频 → 打开评论区 → 往下滚几屏把评论都加载出来
        → 在接口返回里找我们那段文字（找不到再看页面文字）。
        返回 {"found": bool, "total": int, "source": "api"/"dom"/"-"}
        """
        key = (text or "").strip()[:12]
        if not key or not aweme_id:
            return {"found": False, "total": 0, "source": "-"}

        got: list[dict] = []

        def on_resp(r: Response) -> None:
            try:
                if "comment/list" in r.url:
                    got.append(r)
            except Exception:
                pass

        def walk(o, out: list) -> None:
            """评论可能嵌在 comments / data / 多层里，递归挖出来。"""
            if isinstance(o, dict):
                u = o.get("user") or {}
                if isinstance(o.get("text"), str) and "cid" in o:
                    out.append((u.get("nickname") or "", o["text"]))
                for v in o.values():
                    walk(v, out)
            elif isinstance(o, list):
                for v in o:
                    walk(v, out)

        rows: list[tuple[str, str]] = []
        self.page.on("response", on_resp)
        try:
            self._goto(f"{DOUYIN}/video/{aweme_id}")
            # 图文作品会 302 到 /note/，评论区默认收起，先等页面稳、再展开面板，
            # 否则 comment/list 根本不会发出来，会误判「评论不存在」。
            self._wait_comment_ready(timeout=14000)
            self._open_comment_panel()
            for sel in ('[data-e2e="comment-icon"]', 'span:has-text("评论")',
                        'div[class*="commentIcon"]'):
                try:
                    loc = self.page.locator(sel)
                    if loc.count() and loc.first.is_visible():
                        loc.first.click(timeout=2000)
                        break
                except Exception:
                    continue
            self.page.wait_for_timeout(random.randint(600, 1000))
            # 滚评论列表，把分页都拉出来
            for _ in range(max(1, scrolls)):
                try:
                    self._eval(
                        """() => {
                          const box = document.querySelector('[data-e2e="comment-list"], .comment-mainContent, div[class*="commentList"]');
                          if (box) box.scrollTop = box.scrollHeight;
                          else window.scrollBy(0, 1800);
                        }"""
                    )
                except Exception:
                    pass
                self.page.wait_for_timeout(random.randint(500, 800))
            for r in got:
                try:
                    walk(r.json(), rows)
                except Exception:
                    pass
        except Exception as e:
            self.log(f"  （回查失败：{str(e).splitlines()[0][:80]}）")
        finally:
            try:
                self.page.remove_listener("response", on_resp)
            except Exception:
                pass

        # 按 (昵称, 文字) 去重
        seen = set()
        uniq: list[tuple[str, str]] = []
        for u, t in rows:
            k = (u, t)
            if k in seen:
                continue
            seen.add(k)
            uniq.append((u, t))

        found = any(key in t for _, t in uniq)
        nick_ok = None
        if found and nickname:
            nick_ok = any((key in t) and (nickname in u) for u, t in uniq)
        if not found:
            # 接口没抓到就退回看页面文字
            try:
                dom = self._eval("() => document.body.innerText") or ""
            except Exception:
                dom = ""
            if key in dom:
                return {"found": True, "total": len(uniq), "source": "dom", "nickname_ok": None}
        return {"found": found, "total": len(uniq),
                "source": "api" if uniq else "-", "nickname_ok": nick_ok}

    # ------------------------------------------------------------------ 私信
    _DM_BAD_HINTS = ("发送失败", "操作频繁", "访问频繁", "对方未关注", "已限制", "账号异常", "私信功能已关闭")

    def _dm_panel_text(self) -> str:
        """私信面板里可见的文字。

        抖音有两种私信形态：右侧常驻面板（componentsRightPanel）和浮层小窗（popup）。
        容器找不到时直接退回 body.innerText——宁可多抓，也别把「已发出」误判成失败。
        """
        try:
            return self._eval(
                r"""() => {
                  const ed = document.querySelector('.messageMsgInputcontainer [contenteditable="true"]')
                         || document.querySelector('[data-placeholder="发送消息"]');
                  let p = ed;
                  for (let i = 0; i < 10 && p; i++) {
                    const c = (p.className || '').toString();
                    if (c.includes('componentsRightPanel') || c.includes('popupContainer')) break;
                    p = p.parentElement;
                  }
                  if (p && p.innerText && p.innerText.replace(/[\u200b\s]/g, '').length > 0) return p.innerText || '';
                  return document.body.innerText || '';
                }"""
            ) or ""
        except Exception:
            return ""

    def detect_private_account(self) -> bool:
        """当前页面上是不是「私密账号」（作品设为仅自己可见）

        判据：主页上有一行字「**私密账号**」。

        ⚠ **必须在用户主页上判**：搜索结果页上不会有这行字，
        判了就是 False（假的「不是私密账号」）。
        所以 open_dm 打开主页之后要再判一次。

        ⚠ 页面上的「私密作品」是另一回事（某几条作品设了私密），
        跟「私密账号」不是一回事，所以这里精确匹配「私密账号」四个字。
        """
        try:
            body = self._body_text() or ""
        except Exception:
            return False
        return "私密账号" in body

    def _classify_dm_input_failure(self):
        """「私信输入框没渲染出来」→ 判定**是谁的问题**

        ⚠ 这两种必须分开（2026-12-24 实测截图证据）：
          · **对方是私密账号** → 主页显示「私密账号 / 发起关注请求，
            通过后即可查看该账号内容」→ 点「私信」只弹出消息面板、
            **不打开会话** → 输入框永远不会出现 → 我们**永远发不出去**
            → 归类为「对方侧」（DM_FAIL_TARGET）→ 跳过这条，不停手。
          · **我们环境的问题**（无头模式、验证码中间页…）→ 归类为
            ``DM_FAIL_ENV`` → 退回队列等重试。

        以前这里一刀切报「无头模式下常见，必须用有头模式跑」→
        私密账号被当成「我们环境的错」→ 退回队列**反复重试**
        （实测一天 26 次失败全是这一种），白花时间还加重风控。

        ⚠ 误判方向不对称：
          把「对方的问题」当成「环境问题」→ 白重试（浪费，不丢线索）；
          把「环境的问题」当成「对方的问题」→ **直接跳过 = 静默丢线索**。
          所以拿不准时要往「环境问题」那边偏。
        """
        if self.is_private_account:
            return None, (
                "对方是私密账号（主页显示「私密账号」，需先关注才能查看）"
                "—— 私信发不出去，这条跳过"
            ), DM_FAIL_TARGET
        return None, "私信输入框没渲染出来（无头模式下常见，必须用有头模式跑）", DM_FAIL_ENV

    def open_dm(self, sec_uid: str):
        """打开某人的私信面板，返回 (输入框元素, 失败原因, 失败分类)。

        失败分类见 ``send_dm`` 的说明：是谁的问题，决定了要不要停手。

        抖音主页上有两个「私信」按钮，第一个是 0×0 隐藏的，
        直接 locator('button:has-text("私信")').first.click() 会一直等可见性超时。
        """
        self._goto(f"{DOUYIN}/user/{sec_uid}")
        self.page.wait_for_timeout(random.randint(3500, 5200))
        self.check_risk()
        # 私密账号要**在主页上**才判断得准（搜索结果页上没有那行字）
        self.is_private_account = self.detect_private_account()

        loc = self.page.locator('button:has-text("私信")')
        picked = None
        for i in range(min(loc.count(), 6)):
            b = loc.nth(i)
            try:
                if b.is_visible():
                    picked = b
                    break
            except Exception:
                continue
        if picked is None:
            self._shot("no_dm_button")
            # 【2026-11-15】找不到私信按钮有两种完全不同的原因，
            # 必须分开：对方关了私信（对方侧）vs 我们的页面根本没渲染出来（我们侧）。
            # 混在一起的后果很具体：2026-11-15 抖音给我们的会话弹了验证码中间页，
            # 主页渲染成空白 → 找不到私信按钮 → 被当成「对方关了私信」→
            # 又被当成「私信被限流」→ 停掉整个触达，还发了一张
            # 自相矛盾的红卡片（「原因：私信被限；怎么办：评论被静默吞」）。
            body = self._body_text() or ""
            title = self._page_title()
            if "验证" in title or "验证码" in title or "用户不存在" in body \
                    or len(body.strip()) < 60:
                return None, (
                    f"主页没渲染出来（标题「{title or '空'}」），"
                    f"多半是抖音给这个会话弹了验证页，不是对方的问题",
                    DM_FAIL_ENV)
            return None, "主页上没找到可见的「私信」按钮（可能对方关闭了私信）", DM_FAIL_TARGET
        try:
            picked.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            picked.click(timeout=5000)
        except Exception:
            picked.click(force=True)
        self.log("  已点开私信面板")

        deadline = time.time() + 15
        while time.time() < deadline:
            for sel in ('.messageMsgInputcontainer [contenteditable="true"]',
                        '[data-placeholder="发送消息"]',
                        '[data-slate-editor="true"]'):
                try:
                    cand = self.page.locator(sel)
                    for i in range(min(cand.count(), 4)):
                        el = cand.nth(i)
                        if el.is_visible():
                            return el, "", ""
                except Exception:
                    continue
            self.page.wait_for_timeout(500)
        self._shot("no_dm_input")
        # ⚠ 「输入框没渲染」有**两种**完全不同的情况，必须分开：
        #   对方是私密账号（永远发不出去）vs 我们环境的问题（可以重试）。
        #   截图证据 + 详细说明见 ``_classify_dm_input_failure``。
        return self._classify_dm_input_failure()

    def send_dm(self, sec_uid: str, text: str) -> dict:
        """给指定用户发一条私信。返回 {ok, msg, shot, kind}。

        平台限制：对方回复或关注你之前，只能发送一条文字消息。
        所以调用方必须自己保证「同一个人只发一次」。

        ``kind`` 告诉调用方**这次失败是谁的问题**（2026-11-15 加）：
        - ``target_unavailable``：对方主页上没有私信按钮 → **对方**关了私信，
          我们永远发不出去，但账号一点事都没有
        - ``env_issue``：输入框没渲染 / 内容没输进去 → 我们自己的环境问题
        - ``platform_blocked``：平台把私信拦了 → **只有这一种**才可能是账号被限流

        以前这三种混在一起，都算「私信发不出去」，连续 2 条就判定
        「私信功能被限了」并停手 —— 2026-11-15 实测就是这么误停的：
        4 条失败全是「对方关了私信」，而那之后评论照样连发 3 条全成功。
        """
        self.ensure_login()
        el, why, fail_kind = self.open_dm(sec_uid)
        if el is None:
            return {"ok": False, "msg": why, "kind": fail_kind or DM_FAIL_TARGET,
                    "is_private": bool(self.is_private_account)}

        # 私信编辑器是 Slate，点一下必须真的拿到焦点，否则 keyboard.type 会打进虚空。
        # 所以要显式校验 document.activeElement，没焦点就再点/整段插入，最多试 3 轮。
        def _editor_text() -> str:
            try:
                return self._eval(
                    """() => { const e = document.querySelector('.messageMsgInputcontainer [contenteditable="true"]')
                                     || document.querySelector('[data-placeholder="发送消息"]');
                        return e ? (e.innerText || '') : ''; }"""
                ) or ""
            except Exception:
                return ""

        def _focused() -> bool:
            try:
                return bool(self._eval(
                    """() => { const a = document.activeElement;
                        return !!a && a.getAttribute && a.getAttribute('data-slate-editor') === 'true'; }"""
                ))
            except Exception:
                return False

        typed = ""
        for attempt in range(1, 4):
            try:
                el.click(timeout=4000)
            except Exception:
                try:
                    el.click(force=True)
                except Exception:
                    pass
            self.page.wait_for_timeout(random.randint(400, 800))
            if not _focused():
                # 坐标点一下编辑器中心，比 force click 更接近真人
                try:
                    box = el.bounding_box()
                    if box:
                        self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                        self.page.wait_for_timeout(400)
                except Exception:
                    pass
            try:
                self.page.keyboard.type(text, delay=random.randint(25, 55))
            except Exception:
                pass
            self.page.wait_for_timeout(random.randint(500, 900))
            typed = _editor_text().strip()
            if typed:
                break
            self.log(f"  ⚠️ 私信输入第 {attempt} 次没进去，重试")
        if not typed:
            self._shot("dm_type_fail")
            return {"ok": False, "msg": "私信内容没输进去", "kind": DM_FAIL_ENV,
                    "is_private": bool(self.is_private_account)}

        before = self._dm_panel_text()

        # 私信发送键是输入行右侧那枚红色按钮（svg.messageMsgInputpublishBtn.e2e-send-msg-btn）。
        # 实测「点一次」偶尔会落空（面板刚渲染完、按钮还没接管点击），所以这里做三层兜底：
        # ①静默点击 svg ②按按钮坐标真鼠标点 ③回车。每次点完都看输入框有没有被清空。
        def _send_once() -> str:
            for sel in (".messageMsgInputinputAction:has(svg.e2e-send-msg-btn)",
                        "svg.e2e-send-msg-btn"):
                try:
                    b = self.page.locator(sel).first
                    if not b.count():
                        continue
                    b.click(force=True, timeout=1500)
                    self.page.wait_for_timeout(1200)
                    if not _editor_text().strip():
                        return "click"
                except Exception:
                    continue
            try:
                box = self.page.locator("svg.e2e-send-msg-btn").first.bounding_box()
                if box:
                    self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    self.page.wait_for_timeout(1200)
                    if not _editor_text().strip():
                        return "mouse"
            except Exception:
                pass
            try:
                self.page.keyboard.press("Enter")
                self.page.wait_for_timeout(1200)
                if not _editor_text().strip():
                    return "enter"
            except Exception:
                pass
            return ""

        # 只点一次。私信的发送是「点了就可能已经送达」的不可逆动作，
        # 绝对不能因为「没看到反馈」就再点一次——那会给客户发重复消息。
        how = _send_once()
        self.page.wait_for_timeout(1500)
        self.check_risk()

        left = _editor_text().strip()
        panel = self._dm_panel_text()
        head = text[:12]
        bad = [w for w in self._DM_BAD_HINTS if w in panel and w not in before]

        if bad:
            shot = self._shot("dm_fail")
            return {"ok": False, "msg": f"私信被拦：{bad[0]}", "shot": shot,
                    "kind": DM_FAIL_BLOCKED,
                    "is_private": bool(self.is_private_account)}
        # 点过发送键就认为「已尝试投递」，不再二次点击；
        # 页面没清空也只记「未确认」，由 pipeline 决定怎么留痕。
        if how or not left:
            self.log(f"  ✓ 私信已发出（{how or 'input-cleared'}）")
            return {"ok": True, "msg": "已发送",
                    "is_private": bool(self.is_private_account)}

        return {"ok": True, "msg": "已发送（未确认：输入框没清空，按不重发处理）",
                "is_private": bool(self.is_private_account)}
