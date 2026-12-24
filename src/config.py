"""配置管理模块 — 加载和管理应用配置"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings

# 项目根目录（app.py 所在目录）
# 在Docker容器中工作目录是 /app，直接使用 cwd
# fallback 用本文件路径推导：src/config.py -> src -> <项目根>
# 修复：原实现多走了一层 .parent，会指向项目的上一级目录
import os
_cwd = Path(os.getcwd())
_PROJECT_ROOT_FALLBACK = Path(__file__).resolve().parent.parent
PROJECT_ROOT = _cwd if (_cwd / "config.yaml").exists() else _PROJECT_ROOT_FALLBACK
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


class AppConfig(BaseModel):
    """应用基础配置"""
    name: str = "douyin-ppp"
    host: str = "0.0.0.0"
    port: int = 9527
    debug: bool = False


class DouyinConfig(BaseModel):
    """抖音相关配置"""
    cookie: str = ""
    cookie_expire_warning_hours: int = 24
    # 手动指定 WebSocket URL 模板，留空则自动获取
    # 在浏览器 F12 中获取抖音直播间的 WebSocket URL，填在这里
    # URL 中的 room_id 会自动替换
    websocket_url_template: str = ""


class XhsConfig(BaseModel):
    """小红书相关配置"""
    cookie: str = ""
    cookie_expire_warning_hours: int = 24


class DouyinVideoConfig(BaseModel):
    """抖音视频评论配置（独立于直播监控的 Cookie）"""
    cookie: str = ""
    cookie_expire_warning_hours: int = 24


class MonitorItem(BaseModel):
    """监控账号项"""
    name: str
    sec_user_id: str
    room_id: str = ""
    websocket_url: str = ""  # 手动指定的 WebSocket URL（带签名）
    enabled: bool = True
    tags: list[str] = []


class LiveDetectionConfig(BaseModel):
    """开播检测配置"""
    interval: int = 60          # 检测间隔(秒)
    timeout: int = 15           # 超时(秒)
    max_failures: int = 5       # 连续失败上限
    retry_interval: int = 300   # 失败后重试间隔(秒)
    # 同时最多起几个浏览器做检测
    #
    # 为什么要有这个上限（2026-11-13 实测）：
    #   14 个门店账号**并发**各启一个 Chromium（Playwright 的 sync API
    #   不能跨线程共用，所以并发靠线程数堆），实测整个检测器吃掉
    #   **290% CPU**（10 核机器，load average 17~27），
    #   把触达那边的浏览器挤得搜索从 20 秒变成 46 秒 ——
    #   而触达每分钟都在真发消息，产出的线索是直接的业务价值。
    #
    #   限到 4 个 → CPU 降到 ~85%，代价是一轮检测从 ~15 秒变成 ~55 秒
    #   （开播后平均多等 40 秒才被发现）。
    #   这是业务取舍：多等 40 秒 = 可能漏掉直播间最前面那批弹幕。
    max_concurrency: int = 4

    # ---- 请求节流：两次检测请求之间至少隔多少秒（2026-11-15 加）----
    #
    # 背景：2026-11-15 实测，18 个账号 ÷ 60 秒 = 每 3.3 秒一个请求，
    # 这个密度触发了抖音的**全局**风控 —— 连全新 profile 都放行不了
    # （页面全被降级成壳页 → 检测器说「没开播」→ 采集器不起 → 弹幕全丢）。
    #
    # ⚠ 并发上限管不了这个：并发控制「同时开几个浏览器」，
    #   但一轮的**总请求量**没变。限流看的是速率。
    #
    # 6 秒 → 18 个账号一轮 ≈ 110 秒，速率压到每分钟 10 个请求。
    # 代价是发现开播慢一点（弹幕会晚 1~2 分钟开始抓），
    # 换来的是「一整天的弹幕全丢」不会发生。
    # 设成 0 = 不节流（不推荐，实测会被限流）。
    min_request_interval: float = 6.0

    # ---- 检测器的「登录态」从哪来（2026-11-14 加）----
    #
    # 背景：检测靠抖音 Web 端用户接口判定开播，而那个接口**必须登录态**：
    #   未登录 cookie → HTTP 200 但 body 0 字节（什么都拿不到）
    #   登录态 cookie → 25KB，含 room_data.status=2
    #
    # 而登录态是会过期的 —— 一过期，检测器对所有账号一律「未检测到直播」，
    # 采集器永不启动，**一整天的弹幕全丢**，日志上却一片正常
    # （因为 get_cookie_status() 只查 ttwid 那个匿名令牌）。
    #
    # 所以检测器不再依赖 config 里那份会过期的 cookie，
    # 而是从触达那个**真浏览器**的 profile 里复制一份登录态过来用
    # （用户在 Edge 里正常用抖音，sessionid 会自己续期）。
    #
    # profile_source: 源 profile 目录（默认用触达那个）
    profile_source: str = ""
    # profile_slots: 准备几份副本（并发检测时一人一份，避免抢 profile 锁）
    profile_slots: int = 4
    # seed_refresh_minutes: 副本多久重新复制一次（登录态会换新，要跟上）
    seed_refresh_minutes: int = 30
    # cookie_refresh_minutes: 多久从源 profile 重读一次明文 cookie（防止登录态过期）
    cookie_refresh_minutes: int = 15


class WebSocketConfig(BaseModel):
    """WebSocket 连接配置"""
    heartbeat_interval: int = 5
    reconnect_initial_delay: int = 2
    reconnect_max_delay: int = 60
    max_reconnect_attempts: int = 0   # 0=无限
    log_unknown_messages: bool = False


class StorageConfig(BaseModel):
    """存储配置"""
    db_path: str = "data/db/douyin_ppp.db"
    export_dir: str = "data/exports"
    flush_interval: int = 10       # 内存刷写间隔(秒)
    excel_max_rows: int = 100000   # 单次导出最大行数


class LoggingConfig(BaseModel):
    """日志配置"""
    level: str = "INFO"
    file_path: str = "data/logs/app.log"
    rotation: str = "50 MB"
    retention: str = "7 days"


class LLMFeaturesConfig(BaseModel):
    """LLM 分析功能开关"""
    sentiment: bool = True       # 情感分析
    intent: bool = True          # 意图分类
    competitor: bool = False     # 竞品识别
    user_profile: bool = False   # 用户画像


class LLMConfig(BaseModel):
    """LLM 模型配置"""
    enabled: bool = False
    provider: str = "openai"     # openai / deepseek / minimax / minimax_intl / local / custom
    api_key: str = ""
    base_url: str = ""           # 可选，用于代理或本地服务；留空则按 provider 取默认值
    model: str = "gpt-4o-mini"   # 模型名称

    # 成本控制
    max_cost_per_batch: float = 0.5   # 每批最大成本（元）
    daily_budget: float = 10.0         # 每日预算上限（元）

    # 分析功能开关
    features: LLMFeaturesConfig = Field(default_factory=LLMFeaturesConfig)

    # 批处理配置
    batch_size: int = 50         # 每批处理评论数
    timeout: int = 60            # API 超时时间（秒）
    max_tokens: int = 4000       # 单次响应最大 token
    temperature: float = 0.2     # 分类任务用低温，保证结构化输出稳定


class LeadConfig(BaseModel):
    """购车意向线索筛选配置"""
    enabled: bool = False
    # 实时判定：弹幕进来即打分（纯规则，不依赖 LLM）
    realtime_enabled: bool = True
    # 实时命中后是否立即推送飞书群
    realtime_push: bool = True
    # 同一用户两次推送的最小间隔（分钟），防刷屏
    push_cooldown_minutes: int = 30
    # 只有达到该意向等级的弹幕才进入线索池（high / medium / low）
    min_intent_level: str = "low"
    # 扫描回溯时间窗（小时）
    lookback_hours: int = 24
    # 后台自动扫描间隔（秒）
    scan_interval: int = 300
    # 每批送给 LLM 的用户数
    batch_size: int = 20
    # 每日 LLM 调用预算（次），超限自动暂停扫描
    daily_call_limit: int = 200
    # 是否把联系方式单独抽成高优先级线索
    contact_priority: bool = True


class NotifyConfig(BaseModel):
    """飞书群机器人通知配置"""
    enabled: bool = False
    webhook_url: str = ""
    # 加签密钥（群机器人「签名校验」开启时必填）
    secret: str = ""
    # 推送哪些意向等级
    push_levels: list[str] = ["high", "medium"]
    # 只推送带联系方式的线索
    contact_only: bool = False
    # 单条消息最多包含的线索数
    max_per_message: int = 5
    # 推送后是否把线索标记为「已推送」
    mark_pushed: bool = True

    # ---- 飞书私聊通知（给人发，不是往群里推）----
    # 用途：触达撞上验证码/风控时立刻叫人。
    # 走 lark-cli 的 bot 身份给你发私聊，手机飞书也能收到推送。
    lark_im_enabled: bool = False
    # 收信人的 open_id（lark-cli auth status 里能看到）
    lark_im_open_id: str = ""
    # 用哪个身份发：bot=应用给你发（推荐），user=你自己的账号发
    lark_im_identity: str = "bot"

    # ---- 触达告警：飞书群机器人 ----
    #
    # 为什么单独一套，不复用上面的 webhook_url：
    #   上面那个是「新线索推送」（默认关着），这个是「触达出事了叫人」——
    #   后者**必须有人看到**，两者要去的群可能不是同一个。
    #
    # 为什么必须走群、不能只走私聊（2026-11-12 实测）：
    #   lark-cli 私聊消息**发得出去**（返回 ok=true，消息确实到了），
    #   但飞书私聊会话在手机上**不产生推送**——消息躺在那儿，人根本不知道。
    #   群消息才会推，而且可以 @ 人（@ 会触发强提醒）。
    #   所以「要提醒我」= 群机器人发一张红卡片 + @你。
    risk_webhook_enabled: bool = True
    # 群机器人的 Webhook 地址
    # （群设置 → 群机器人 → 添加机器人 → 自定义机器人 → 复制地址）
    risk_webhook_url: str = ""
    # 群机器人开了「签名校验」时的密钥
    risk_webhook_secret: str = ""
    # 要 @ 谁的 open_id（留空就只发卡片不 @ 人）
    risk_at_open_id: str = ""

    # ---- 业务告警（2026-12-13 加）----
    #
    # 「拿到新电话」和「今天有弹幕却 0 线索」这两件事，
    # 都得**主动**告诉人 —— 邮件/表格里的状态没人会主动去看，
    # 而这两件事漏掉的代价分别是「少一个能马上打的客户」和「整天的线索全丢」。
    #
    # 都走告警群（risk_webhook）：那个群验证过「手机上会推、@ 会强提醒」。
    alert_new_phone: bool = True
    alert_zero_leads: bool = True
    # 「今天有弹幕却 0 线索」告警的触发门槛：
    # 今天的聊天弹幕少于这个数就不查（弹幕太少时 0 线索是正常的）。
    alert_zero_leads_min_chats: int = 30
    # 看门狗**自己**查不到数据时也要报警（默认开）。
    #
    # 为什么单独一个开关：看门狗是用来发现故障的，
    # 它自己坏了却一声不吭 = 「专门发现故障的东西自己坏了也不吭声」，
    # 跟 12-08 那次静默丢两天半是同一类错。
    #（这个开关只有在 alert_zero_leads 开着的时候才有效 —— 看门狗关了就不存在「瞎不瞎」）
    alert_watchdog_blind: bool = True
    # 「弹幕在收，但一条都没进库」也要报警（默认开）。
    #
    # 为什么必须单独一个：零线索告警的判据是「今天弹幕 ≥30 条 且 线索=0」，
    # **一条弹幕都没进来时它永远不会报** ——
    # 恰恰「完全没数据」是最严重的情况，却被判据挡在门外
    # （2026-12-14 写库坏了 6 小时就是这么悄无声息过去的）。
    alert_ingest_stalled: bool = True
    # 「数据库写不进去了」告警（默认开）。
    alert_db_locked: bool = True
    # 「触达通道卡住了」告警（默认开，2026-12-22 加）。
    #
    # 2026-12-22 实测：12-16 19:55 有一条线索卡在「搜人」那一步，
    # 消费者串行 → 后面 339 条全堵在队列里，**整整 6 天零触达**。
    # 而服务活着、网页正常、状态还显示「运行中」——外部完全看不出来。
    #
    # 判据：队列里有货，且「距上次跑完一条」超过下面的分钟数。
    alert_outreach_stalled: bool = True
    alert_outreach_stalled_minutes: int = 30
    # 「批量触达这一轮卡住了」告警（默认开，2026-12-24 加）。
    #
    # ⚠ 为什么必须和上面那个阈值**分开**：
    #   上面那个（30 分钟）会被「等人扫码的时长 +5」顶上去
    #   （即时触达的单条硬超时比扫码时长长，不然会把合法的等待误报成卡死）。
    #   但批量那一轮**没有**这个约束 —— 等人工扫码时 `waiting_human=True`，
    #   判据本身就会豁免，**不需要**把阈值顶到 35 分钟。
    #
    # 实测依据（2026-12-24 量了 106 条真实线索）：
    #   · 单条处理耗时：中位 12.3s、p99 19.5s、最大 21.5s
    #   · 相邻两条之间的进度间隔：最多约 150s（含每 5 条一次的 60-90s 休息）
    # 所以 8 分钟有 3 倍以上余量，而原来的 35 分钟把每次卡死的损失
    # 拉到了 35 分钟（一晚上卡 3 次 = 白扔 1.75 小时）。
    alert_outreach_batch_stalled: bool = True
    alert_outreach_batch_stalled_minutes: int = 8

    # ---- 多维表格（线索表）----
    bitable_enabled: bool = False
    bitable_app_id: str = ""       # 企业自建应用 App ID
    bitable_app_secret: str = ""   # 企业自建应用 App Secret
    bitable_app_token: str = ""    # 多维表格 App Token
    bitable_table_id: str = ""     # 数据表 ID（tbl...）
    # 是否在推送群消息的同时写入多维表格
    bitable_sync_with_push: bool = True
    # 备选认证：用户 access token（与企业自建应用二选一）。
    # 后台自跑程序推荐用 app_id/app_secret；user_token 适合临时排查，
    # 但会过期，过期后需要重新授权。
    bitable_user_token: str = ""
    # 写入后端：auto / http / lark_cli
    #   http     —— 直连开放平台（app 凭据或 user_token）
    #   lark_cli —— 交给 lark-cli 写，认证与 token 续期由 lark-cli 负责
    #   auto     —— 有 app 凭据走 http，否则走 lark_cli
    bitable_backend: str = "auto"
    # lark_cli 后端：用哪个身份调 lark-cli（user = 当前授权用户，bot = 绑定应用）
    bitable_lark_cli_identity: str = "user"
    # lark_cli 可执行文件路径（留空自动探测；launchd 的 PATH 很短，建议显式指定）
    bitable_lark_cli_path: str = ""
    # 哪些意向等级自动写入多维表格
    bitable_levels: list[str] = ["high", "medium", "low"]
    # 同一用户两次写表的最小间隔（分钟），避免频繁更新
    bitable_cooldown_minutes: int = 5
    # 多久把飞书表里销售改过的状态拉回本地（分钟）。
    # 「处理状态」「触达状态」是双向字段：销售在飞书改，本地也要跟着变。
    bitable_pull_interval_minutes: int = 5
    # 多久对账一次「联系方式」（分钟）：
    # 本地有电话、飞书表里却是空的 → 补进去。
    # 销售只看飞书表的「联系方式」列，那列空着 = 这个客户留过电话没人知道。
    contact_sync_interval_minutes: int = 30


class OutreachConfig(BaseModel):
    """抖音触达（搜人 + 作品留言）配置

    安全阀的默认值刻意保守：干跑默认开、每日上限小、间隔长。
    真要放开（dry_run=False）应该由用户在配置页明确改。
    """
    enabled: bool = False
    # 全自动模式（关闭时需在页面上手动触发）
    auto_mode: bool = False
    # 自动模式每隔多少分钟跑一轮
    auto_interval_minutes: int = 60
    # 自动模式每轮最多处理几条
    auto_max_per_run: int = 10
    # 自动模式默认**干跑**（只生成话术不发送）
    #
    # 为什么默认干跑：自动 = 无人值守。无人值守时真发评论，
    # 一旦撞风控人不在电脑前就白跑一轮，还可能把号搞废。
    # 要「自动真发」必须在页面上显式关掉这个开关。
    auto_dry_run: bool = True

    # ---- 自动模式：连续跑 ----
    #
    # 用户要求（2026-11-12）：「打开自动触达，就会一直自己去触达了，
    # 包括有新进的也会自动触达」。
    #
    # 老逻辑是「每隔 N 分钟跑一轮」——两轮之间要空等 N 分钟，
    # 新进的线索要等到下个周期才被处理，队列排空后也是干等一个周期。
    #
    # 连续模式改成：
    #   · 轮完立刻接下一轮（只隔一个很短的换手间隙）
    #   · 队列空了不空等，每 auto_idle_poll_seconds 秒看一眼有没有新线索
    #   · 撞验证码/登录失效 → 暂停，等人处理（不硬撞）
    #
    # ⚠ 连续跑不等于没有节奏：轮内每条之间的自适应间隔（20-30 秒）、
    #   每 5 条的长休息、每日上限、30 天去重全都照旧。
    #   连续模式只是**去掉轮与轮之间的那段空等**。
    auto_continuous: bool = True
    # 两轮之间的换手间隙（秒）：上一轮刚结束要给浏览器收尾的时间
    auto_round_gap_seconds: int = 60
    # 队列空了之后多久看一眼有没有新线索（秒）
    auto_idle_poll_seconds: int = 30
    # 搜索接口被限流后，暂停自动触达多少分钟（到点自动重试）
    #
    # 为什么要有这个：抖音网页版的搜索被限流 = 「你搜太频繁了」。
    # 这时候继续跑等于拿限流去撞限流，窗口一直续着。
    # 实测（2026-11-13）：连续模式下一轮接一轮地撞，一小时把 100 多条
    # 完全有效的线索全撞死了。停 30 分钟等它自己恢复最划算。
    search_pause_minutes: int = 30
    # ---- 作品列表接口被限流（2026-11-26 新增）----
    #
    # 抖音把「主页作品列表」接口静默降级时，页面自己发的请求回到
    # **HTTP 200 + 0 字节**，主页作品网格也渲染不出来。
    # 同期资料接口/弹幕/私信都正常 —— 只有取作品这条路被挡。
    #
    # 为什么必须熔断：以前「抓不到」被当成「没作品」→ 改发私信，
    # 一批**有作品**的老客户被私信顶掉、再也不会留言（实测 543 条误判）。
    # 现在抓不到就退回队列（不消耗），连续几条还抓不到就停手告警。
    # 连续几条抓不到就停手（停手后线索都退回队列，一条不消耗）
    works_fail_stop_threshold: int = 3
    # 作品接口被限流后，暂停自动触达多少分钟（到点自动重试）
    #
    # 为什么是 60 而不是 30（2026-11-26 实测）：
    #   限流的断点正好落在触达最密集的那一小时（12 点抓到 44 条作品，
    #   13 点掉到 3 条，14 点起归零）—— 是我们自己把这条接口打密了。
    #   暂停太短 → 每半小时撞一次 → 限流窗口一直续着，永远恢复不了。
    works_pause_minutes: int = 60
    # 每日留言上限（防风控）—— **0 = 不限**（2026-11-27 用户要求）
    #
    # 用户原话：「自动触达不要设限制，可以一直触达」。
    # 以前默认 30、配置 100：发满了就整轮停手、暂停到次日 00:05，
    # 而且「网页上手动解除暂停」也没用（判定还是「已发满」→ 立刻又停）。
    #
    # ⚠️ 0 是**合法取值**，别用 `or 默认值` 把它吞掉：
    #   `int(o.daily_limit or 30)` → 0 会被当成 30（0 是 falsy）。
    #   代码里凡是判「不限」的地方都必须写成 `daily_limit > 0` 才算有上限。
    daily_limit: int = 0

    # ---- 新线索即时触达（2026-11-18 新增）----
    #
    # 用户要求：「新进线索自动触达，开启后，有新的符合要求的抖音号进来，
    # 就立刻触达，其他的抖音号不管」。
    #
    # 和 auto_mode 的分工：
    #   auto_mode    = 批量轮询（一轮一批，轮与轮之间有间隙）
    #   auto_instant = 事件驱动（线索一落库就排进队列，一轮到就发）
    # 两者共用同一套风控机制，但**互不依赖** —— auto_mode 关着也能用本功能。
    #
    # ⚠ 首次上线默认**干跑**：这是一条全新的代码路径，
    #   先看搜人→挑作品→生成话术→写记录整条链路通不通，
    #   确认没问题再在页面上关掉这个开关切真发。
    auto_instant: bool = False
    auto_instant_dry_run: bool = True
    # 两次即时触达之间的最小间隔（秒）
    #
    # 为什么必须自己加（2026-11-18 实测代码）：
    #   worker 的自适应间隔是**两条之间**才 sleep 的
    #   （`if idx < len(picked)` —— 一轮只有一条就不睡）。
    #   即时触达每次只跑一条 → 间隔不生效 → 新线索密集时会连着发，
    #   等于拿账号硬撞风控。所以这里自己控速。
    #
    # ⚠ 这是**节奏**不是数量：0 = 不限速（用户要「及时」时可以设 0，
    #   但那样新线索密集时会连着发，风险自负）。
    auto_instant_gap_seconds: int = 30
    # 每小时最多即时触达多少条（第二道保险）—— **0 = 不封顶**
    #
    # 2026-11-27 用户要求：「新线索及时触达，**不设数量限制**」→ 默认改成 0。
    # 以前是 20，弹幕潮来的时候新线索一批一批进，每小时封顶 20 条
    # 会让后面的新线索排队等着 —— 那就不叫「及时触达」了。
    #
    # ⚠ 0 是合法取值，代码里判「封顶」必须写 `cap > 0`，
    #   别用 `or 默认值`（0 会被吞成 20）。
    auto_instant_max_per_hour: int = 0
    # 队列里超过多久的线索**不再**即时触达（秒）
    #
    # 「即时触达」的价值是「客户刚问完价、人还在直播间里，这时候回他」——
    # 隔了大半天的留言没意义，还会把风控额度烧光。
    # 2026-12-22 实测：通道卡住 6 天后恢复，队列里全是几小时前的线索，
    # 一次全发出去既没意义又危险。
    #
    # ⚠ 跳过 ≠ 丢数据：这些线索还在待触达队列里（pending），
    #   要发得靠批量触达（auto_mode，用户自己管）。
    #   0 = 不限制（一直等）。
    auto_instant_max_age_seconds: int = 3600
    # 两次留言之间的随机延时区间（秒）
    #
    # ⚠ 这两个是**兜底值**：开了 adaptive_delay 之后，实际用的是
    #   fast_delay_* / slow_delay_*（见下面）。这里保留给
    #   「关掉自适应」和「老配置」用。
    min_delay: float = 45.0
    max_delay: float = 120.0

    # ---- 自适应间隔：平时快，撞风控自动退 ----
    #
    # 为什么要有两档（2026-11-12 实测）：
    #   一轮 10 条实测每条 137 秒 = 页面操作 57~105 秒 + 条间等待 30~62 秒。
    #   等待占 25~45%，是仅次于页面操作的第二大头。
    #   但它同时是**风控旋钮**：抖音按频率判风险，间隔太快就容易被
    #   要验证码（2026-11-11 有过 3~8 秒间隔导致 10 条全部搜不到的教训）。
    #
    # 所以不能一味调快，也不能一味保守 —— 拆成两档：
    #   · 快档（平时）：20~30 秒 → 一轮时间砍掉约一半
    #   · 慢档（撞过验证码/软风控后）：90~120 秒，且**记住**一段时间
    # 一旦抖音开始要验证，就说明踩线了，这时候继续快等于加速把号搞废。
    adaptive_delay: bool = True
    fast_delay_min: float = 20.0
    fast_delay_max: float = 30.0
    slow_delay_min: float = 90.0
    slow_delay_max: float = 120.0
    # 慢档持续多久（分钟）。期间再撞风控会顺延。
    slow_delay_minutes: int = 60
    # 连续多少条「干干净净」才把慢档撤掉，回到快档
    slow_delay_clear_after: int = 5
    # 单次任务最多处理的线索数
    max_per_run: int = 10
    # 每个用户留言的作品数量
    comments_per_user: int = 1
    # 连续失败多少次自动停止本轮任务
    fail_stop_threshold: int = 3
    # 连续多少条都「搜不到人」就停手（多半是搜索坏了，不是这些人都失效）
    #
    # 注意：单条搜不到人**不算**异常，不计入 fail_stop_threshold。
    # 这里的阈值是另一回事——防的是「抖音改版了 / 搜索被限」导致每条都搜不到，
    # 那时候继续跑就是纯空转。
    not_found_stop_threshold: int = 5
    # 同一条线索搜不到几次，就**跳过**（终态），留给人工验证
    #
    # 默认 1 = **一次搜不到就跳过**（用户 2026-11-13 指示：
    # 「按现在的方法，搜不到应该就是真的搜不到了，继续去触达呀」）。
    #
    # 「现在的方法」指的是单轮内部已经试过三种搜法：
    #   抖音号搜 → 昵称搜 → 抖音号再搜一次（抖音结果不稳定）
    # 三种都试过了还是对不上号，那就是真的搜不到了
    # （改名 / 注销 / 被隐藏 / 号填错），留着它只会白占下一轮的名额。
    #
    # 调大它 = 允许跨轮重试（抖音结果确实是概率性的），
    # 但代价是这些号每轮都会被重新搜一遍，占名额、拖节奏。
    not_found_skip_threshold: int = 1
    # 抖音号搜索失败后要不要**重试一次**
    #
    # 默认**关**（2026-11-13 用户拍板）：
    #   重试就是「把第 1 次原样重做一遍」，只为了对付抖音结果的概率性。
    #   实测当天它触发 2 次、0 次救回过人，每次却赔上 20~40 秒
    #   （抖音的用户列表接口自己就要 20 秒）。
    #   搜不到的人会被直接跳过（终态），下一轮不再碰他；
    #   真要再给一次机会，人工在飞书里把「触达状态」改回「待触达」即可。
    #   （抖音的概率性是**跨轮**的 —— 下一轮再试能救，
    #    同一轮里隔 20 秒再试救不回来。）
    #
    # 打开它 = 每条搜不到的人多花 20~40 秒，换一次概率性失手的保险。
    search_retry: bool = False
    # 浏览器操作超时（秒）
    timeout: int = 30

    # ---- 干跑 / 安全阀 ----
    # 干跑：只生成话术、不发送、不回写状态。**默认开**，确认话术没问题再关。
    dry_run: bool = True
    # 遇到验证码/登录失效/操作频繁立即停手
    stop_on_risk: bool = True
    # 同一抖音号多少天内不重复触达
    dedupe_days: int = 30
    # 每发几条长休息一次（模拟真人节奏）
    rest_every: int = 5
    # 长休息时长（秒）。
    # 原来是 120-240 秒，2026-11-12 用户自己决定缩短到 60-90 秒：
    # 提速改造后一轮 10 条的总耗时里，这次休息占了 2 成。
    # 休息本身仍然保留（撞风控时降频比把号跑废划算），
    # 真出问题了自适应间隔会切慢档（90-120 秒），那是更硬的保护。
    rest_min: int = 60
    rest_max: int = 90
    # 只触达最近多少天发布的作品；找不到再放宽
    recent_days: int = 120
    # 只触达这些意向等级（空 = 全部）
    intent_levels: list[str] = []
    # 只触达这些门店（空 = 全部）
    stores: list[str] = []
    # 只触达这个日期（YYYY-MM-DD）**之后**创建的线索（空 = 不限）
    #
    # 为什么需要（2026-12-23）：
    # 批量触达的积压里混着 212 条更老的线索（多为 10 月的），
    # 而用户批的是「**只发近 3 天的**」。
    # 没有这个开关，一开批量就把老的也一起带走了 —— 超出的那部分
    # 是用户明确没批的。
    #
    # ⚠ 只对**批量**生效（指定了抖音号的那条路不受影响），
    #   否则即时触达会漏掉那些「早于这个日期但刚进来」的线索。
    touch_since: str = ""
    # 批量触达的**上界**（只处理这个时间点之前创建的线索；空 = 不限）
    #
    # 为什么需要（2026-12-24 实测）：
    # 用户批的是「**只发近 3 天的那 136 条**」——
    # 但触达排序是「最近优先」，而新线索持续不断进来
    # → 每轮挑的 30 条全是新线索 → **老积压永远排不上**（饥饿）
    # → 实测老积压一小时一条没动。
    #
    # 加上界之后：批量这一轮只清「批次开始前就积压的那批」，
    # 新线索交给即时触达（用户自己开的，一直开着）。
    #
    # ⚠ 只对**批量**生效（指定了抖音号的那条路不受影响）。
    touch_until: str = ""
    # 触达排序：recent = 最近抓到的优先（默认）/ intent = 高意向优先
    #
    # recent 为什么是默认：直播间里刚问完价的人是最"热乎"的，
    # 他可能人就在直播间等着回复——先给他留言，转化最高。
    sort_by: str = "recent"

    # ---- 浏览器 ----
    # 专用浏览器 profile 目录（扫码一次，长期复用）
    profile_dir: str = "data/outreach_profile"
    # 有头模式更稳；服务器上跑改 True
    headless: bool = False
    # 浏览器窗口摆到屏幕外：看不见、但不挡你干活。
    # ⚠️ 别直接开 headless——抖音对无头浏览器的检测更严，风控风险明显更高。
    #    「看不见窗口」用有头 + 屏幕外实现就够了。
    #
    # window_mode 决定窗口长什么样：
    # - background（默认）：窗口**看得见**，摆在屏幕右侧，在后面自己跑，
    #   不抢焦点、不弹到最前面。你能看见它在干什么，但不影响你干活。
    # - offscreen：完全藏到屏幕外，什么都看不见。
    # - visible：正常显示并置前（扫码登录用）。
    window_mode: str = "background"
    # 拦掉视频/音频的**网络请求**（省流量省 CPU）。
    # 注意：静音本身不靠它——静音由 JS 强制兜底（见 browser.py 的 _MUTE_AUDIO），
    # 这里只管「别下载视频」。关掉的话功能不受影响，只是多耗点资源。
    block_media: bool = True
    # 连续多少次「发送没报错但回查不到评论」判定账号被限流并停手。
    # 这是抖音的**软风控**：页面不弹验证码、不提示操作频繁，就是把评论静默吞掉。
    silent_block_threshold: int = 2
    # 命中风控后冷却多少分钟内不允许再启动触达（避免继续撞风控把号搞废）
    risk_cooldown_minutes: int = 120

    # ---- 验证码：停下来叫人 ----
    # 撞到验证码（短信/拖拽图形）时，触达会：
    #   1. 飞书私聊通知你
    #   2. 把浏览器窗口挪到屏幕中间（默认开，不然窗口在屏幕外你根本看不到验证码）
    #   3. 暂停等你手动验证
    # 你在网页上点「我验证好了，继续」就接着跑；
    # 等超过下面的分钟数没人管，就当放弃、结束本轮。
    #
    # ⚠ 为什么从 15 改成 30（2026-11-13）：
    #   撞验证时人往往不在电脑前（上班、开会），
    #   15 分钟一到就整轮作废，等人回来又得重新开始一轮（重新起浏览器、
    #   重新挑 30 条、重新搜）。给 30 分钟，等人回来还能把这一轮捡起来，
    #   白等的比例小很多。代价：真没人管的话，多占用 15 分钟窗口。
    captcha_wait_minutes: int = 30
    captcha_bring_to_front: bool = True

    # 撞了拼图验证、这一轮又没人管 → 冷却多少分钟内**不再发起搜索**
    #
    # 为什么要有（2026-11-13 实测）：
    #   17:41 撞验证 → 18:00 超时结束
    #   18:09 立刻重开一轮 → 18:10 又撞（抖音还在冷却期里）
    #   两轮全白跑：一轮干等 15 分钟没人管，一轮 1 分钟就撞墙。
    # 冷却期内系统不搜任何东西（省 CPU、省请求、也不加重风控），
    # 到点自动重试并飞书告诉你。
    verify_cooldown_minutes: int = 45

    # 人工验证通过后，同一条线索最多重试几次
    #
    # 为什么要有上限：验证过了立刻回头重试是对的行为
    # （验证码就是在搜这个人时弹的，人已经找到门口了），
    # 但万一抖音立刻又弹一个，就会变成
    # 「验证→重试→再验证→再重试」的循环，把人耗在这儿。
    # 2 次够覆盖「第一次是搜索触发的、第二次是发评论触发的」这种常见情况。
    verify_retry_max: int = 2

    # ---- 私信兜底：没作品的人改发私信 ----
    #
    # 用户 2026-11-14 要求：「如果一个抖音号没有作品，那就发私信」。
    #
    # 为什么值得做：
    #   留言的载体是**作品**。没作品（作品数为 0，或作品全是私密）
    #   的人压根没法留言 —— 实测这种人在待触达池里占比不小，
    #   以前一律「跳过」，等于白捡的客户白白丢掉。
    #   而这些人**确实在直播间问过价**，私信照样能发出去。
    #
    # 为什么必须单独限额（不能跟留言共用额度）：
    #   陌生人私信是抖音管得最严的动作 —— 对方回复/关注你之前只能发一条，
    #   而且私信内容会被审核、可能进「陌生人消息」列表对方暂时看不到。
    #   发太快 → 账号被限制私信功能 → 连留言一起废。
    #   所以私信有自己的日上限、自己的间隔、自己的熔断。
    dm_fallback: bool = True
    # 每天最多发多少条私信（跟留言的 daily_limit 分开算）
    #
    # 2026-11-27：10 → 20（用户早就拍板过 20，配置一直没落地；
    #   这次一并改成 20，跟「不要设限制」的意图一致）。
    # ⚠️ 私信**仍然保留上限**：陌生人私信是抖音管得最严的通道，
    #   发太快会把「私信功能」整个限掉（连留言一起废）。
    #   留言不限、私信有上限，是两个通道各自的风控节奏。
    dm_daily_limit: int = 20
    # 私信之间的间隔（秒）—— 比留言慢得多
    dm_delay_min: float = 90.0
    dm_delay_max: float = 150.0
    # 连续多少条私信发不出去就停手（多半是私信功能被限了）
    dm_fail_threshold: int = 2
    # 私信被限后停多久（分钟）
    dm_pause_minutes: int = 60

    # ---- 留言文案 ----
    # 话术库路径（留空用 src/outreach/templates.yaml）
    templates_file: str = ""
    # 留言最大字数（抖音评论框能发更长，但短的更像真人）
    max_chars: int = 60
    # 称呼前缀，空则不带
    salutation: str = "老板"
    # 称呼变体池：模板变体 × 称呼变体，组合数相乘。
    # 实测待触达池里「价格」角度有 78 条，只靠模板变体必然大量重复。
    # ⚠️ 别加太随便的称呼（卖车的叫「老板」是行业习惯，「亲」就别了）
    salutation_pool: list[str] = ["老板", "这位朋友", "你好"]
    # 是否允许留言里出现「微信/电话/加V」等引流词。
    # ⚠️ 默认关闭：抖音对评论区留联系方式会屏蔽、限流，甚至禁言。
    allow_contact_words: bool = False
    # 发完立刻回查：评论区里真的出现了才算「已留言」。
    # 实测抖音会静默删掉营销味评论，所以这个开关别关。
    verify_after_post: bool = True
    # 发完那条回查滚几屏（1 屏够判断「当场有没有出现」）
    verify_scrolls: int = 1


class Settings(BaseSettings):
    """全局配置（支持环境变量覆盖）"""
    
    app: AppConfig = Field(default_factory=AppConfig)
    douyin: DouyinConfig = Field(default_factory=DouyinConfig)
    douyin_video: DouyinVideoConfig = Field(default_factory=DouyinVideoConfig)
    xhs: XhsConfig = Field(default_factory=XhsConfig)
    monitors: list[MonitorItem] = Field(default_factory=list)
    live_detection: LiveDetectionConfig = Field(default_factory=LiveDetectionConfig)
    websocket: WebSocketConfig = Field(default_factory=WebSocketConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    lead: LeadConfig = Field(default_factory=LeadConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    outreach: OutreachConfig = Field(default_factory=OutreachConfig)

    class Config:
        env_prefix = "DOUYIN_PPP_"
        extra = "ignore"


def load_config(config_path: Optional[str] = None) -> Settings:
    """
    加载配置文件，返回 Settings 实例。
    
    Args:
        config_path: 配置文件路径，默认使用项目根目录下的 config.yaml
        
    Returns:
        Settings 配置对象
    """
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    
    if not path.exists():
        # 返回默认配置
        return Settings()
    
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    
    return Settings(**data)


def save_config(settings: Settings, config_path: Optional[str] = None) -> None:
    """
    将当前配置保存到 YAML 文件。
    
    Args:
        settings: Settings 配置实例
        config_path: 保存路径，默认为项目根目录 config.yaml
    """
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    
    data = settings.model_dump(exclude_none=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, allow_unicode=True, default_flow_style=False, sort_keys=False)


# 全局单例（延迟加载）
_config_instance: Optional[Settings] = None


def get_config() -> Settings:
    """获取全局配置实例（懒加载）"""
    global _config_instance
    if _config_instance is None:
        _config_instance = load_config()
    return _config_instance


def reload_config(config_path: Optional[str] = None) -> Settings:
    """重新加载配置（热更新）"""
    global _config_instance
    _config_instance = load_config(config_path)
    return _config_instance
