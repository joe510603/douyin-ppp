"""
🎯 Douyin PPP — 抖音评论抓取工具
Web UI 入口 (NiceGUI + FastAPI)

用法:
    python3 app.py              # 启动 Web UI
"""

from __future__ import annotations

import asyncio
import signal
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# 确保项目根目录在 sys.path 中
sys.path.insert(0, str(Path(__file__).parent.resolve()))

from nicegui import ui, app

from src.config import get_config, reload_config, save_config, Settings
from src.utils.logger import setup_logging, get_logger
from src.models.comment import MonitorAccount, LiveComment, MessageType
from src.storage.db_storage import DBStorage, init_database, close_database, get_db
from src.processor.comment_processor import CommentProcessor
from src.collector.live_collector import LiveCollector
from src.detector.live_detector import LiveDetector, get_detector, close_detector
from src.utils.cookie_manager import get_cookie_status
from src.web.dashboard import create_dashboard
from src.web.monitor_page import create_monitor_page
from src.web.danmaku_page import create_danmaku_page, push_danmaku
from src.web.data_page import create_data_page
from src.web.lead_page import create_lead_page
from src.web.outreach_page import create_outreach_page
from src.web.config_page import create_config_page
from src.web.log_page import create_log_page
from src.web.video_scrape_page import create_video_scrape_page
from src.web.wordcloud_page import create_wordcloud_page
from src.web.layout import create_app_header
from src.web.service_page import create_service_page
from src.task import TaskManager, get_task_manager, close_task_manager
from src.utils.signer_manager import ensure_signer_running
from src.storage.db_storage import close_cursor

log = get_logger("app")

# ============================================================
# 全局状态
# ============================================================

class AppState:
    """应用全局运行状态"""
    
    def __init__(self):
        # 监控账号运行时状态: {sec_user_id: {name, status, room_id, error_message, ...}}
        self.monitor_states: dict[str, dict] = {}
        
        # 各直播间的采集器实例: {room_id: LiveCollector}
        self.collectors: dict[str, LiveCollector] = {}

        # collector room_id → sec_user_id 列表的反向映射
        # 解决 detector 更新 room_id 后旧 collector 无法通过 room_id 找到 sec_id 的问题
        self._collector_room_to_sec_ids: dict[str, list[str]] = {}
        
        # 全局统计
        self.stats = {
            "start_time": datetime.now(),
            "today_total": 0,
            "total_comments": 0,
            "online_rooms": 0,
        }
        
        # 组件
        self.db: DBStorage | None = None
        self.processor: CommentProcessor | None = None
        self.detector: LiveDetector | None = None
        self.task_manager: TaskManager | None = None
        # 实时购车意向线索服务（规则打分 + 异步落库 + 飞书推送）
        self.lead_service = None
        
        # 调度任务
        self._scheduler_task: asyncio.Task | None = None
        self._flush_task: asyncio.Task | None = None
        self._bitable_pull_task: asyncio.Task | None = None
        # 自动触达调度（定时自动跑，不用人守着点按钮）
        self._outreach_auto_task: asyncio.Task | None = None
        # 「今天有弹幕却 0 线索」看门狗（2026-12-13 加）
        self._zero_lead_watchdog_task: asyncio.Task | None = None
        # 「弹幕在收但没入库」看门狗（2026-12-14 加）
        self._ingest_stall_task: asyncio.Task | None = None
        # 联系方式对账（本地有电话 → 飞书「联系方式」列空着就补上）
        self._contact_sync_task: asyncio.Task | None = None


state = AppState()


# ============================================================
# 核心业务逻辑
# ============================================================

def _get_effective_cookie() -> str:
    """获取包含 ttwid 的有效 cookie"""
    config = get_config()
    douyin_cookie = config.douyin.cookie or ""
    video_cookie = config.douyin_video.cookie or ""
    if "ttwid" in douyin_cookie:
        return douyin_cookie
    if "ttwid" in video_cookie:
        return video_cookie
    return douyin_cookie or video_cookie

async def initialize():
    """初始化所有组件"""
    config = get_config()
    
    setup_logging(
        level=config.logging.level,
        file_path=config.logging.file_path if config.logging.file_path else None,
        rotation=config.logging.rotation,
        retention=config.logging.retention,
    )
    
    log.info("=" * 50)
    log.info("🚀 Douyin PPP 启动中...")
    log.info(f"   版本: 2.0.4")
    log.info(f"   配置: {config.app.name}")
    log.info(f"   端口: {config.app.port}")
    
    # 启动时检查并启动签名服务
    log.info("🔧 检查签名服务状态...")
    # 在 Docker / 多容器场景下，签名服务是独立容器，已经通过 SIGNER_URL 注入，
    # 不要在本容器内尝试启动本地子进程（会失败且会留垃圾进程）。
    import os
    if os.environ.get("DOUYIN_PPP_SKIP_SIGNER_AUTOSTART") == "1":
        log.info("🐳 已设置 DOUYIN_PPP_SKIP_SIGNER_AUTOSTART=1，跳过本地启动签名服务（假设外部已就绪）")
        signer_ok = True
    else:
        signer_ok = await ensure_signer_running()
        if not signer_ok:
            log.warning("⚠️ 签名服务启动失败，将使用 Playwright 回退方案（性能较低）")

    # 启动时检查 Cookie 状态
    cookie = config.douyin.cookie
    cookie_status = get_cookie_status(cookie)
    if cookie_status == "valid":
        log.info("🔐 Cookie 状态：✅ 有效")
    elif cookie_status == "expiring_soon":
        log.warning("🔐 Cookie 状态：⚠️ 即将在 24h 内过期，请及时更新")
    else:
        log.warning("🔐 Cookie 状态：❌ 已失效，检测结果可能不准确，请到 配置管理 更新 Cookie")

    log.info("=" * 50)
    
    # 初始化数据库
    await init_database()
    state.db = get_db()
    
    # 初始化处理器
    state.processor = CommentProcessor()
    
    # 初始化检测器
    state.detector = LiveDetector()

    # 初始化实时购车意向线索服务（规则打分 + 异步落库 + 飞书推送）
    from src.intelligence.lead_service import get_lead_service
    state.lead_service = get_lead_service()
    await state.lead_service.start()
    if config.lead.realtime_enabled:
        log.info(
            f"🎯 实时意向筛查已开启（规则模式，最低等级 "
            f"{config.lead.min_intent_level}，实时推送飞书：{'开' if config.lead.realtime_push else '关'}）"
        )

    # 加载监控账号到运行时状态
    _sync_monitor_states()
    
    log.info("✅ 初始化完成")


def _sync_monitor_states():
    """从配置文件同步监控账号到运行时状态（新增+更新）"""
    config = get_config()
    for acc in config.monitors:
        sid = acc.sec_user_id
        if sid not in state.monitor_states:
            state.monitor_states[sid] = {
                "name": acc.name,
                "sec_user_id": acc.sec_user_id,
                "room_id": acc.room_id or "",
                "enabled": acc.enabled,
                "status": "idle",
                "error_message": None,
                "last_check_time": None,
                "collector": None,
                "viewer_count": 0,  # 初始化在线人数
            }
        else:
            # 已存在的账号：同步 name 和 enabled（改名/启停后实时生效）
            state.monitor_states[sid]["name"] = acc.name
            state.monitor_states[sid]["enabled"] = acc.enabled


async def on_new_comment(comment: LiveComment):
    """新评论回调（采集器触发）"""
    # 处理（清洗/去重）
    processed = state.processor.process(comment) if state.processor else comment
    
    if processed is not None:
        # 写入缓冲区
        if state.db:
            state.db.buffer_comment(processed)
        
        # 推送到弹幕大屏
        push_danmaku(processed.model_dump())
        
        # 更新统计
        state.stats["total_comments"] += 1
        state.stats["today_total"] += 1

        # 实时购车意向判定（纯规则，命中则入队，落库与推送在旁路 worker）
        # 打分极轻（几十微秒），不拖慢采集；落库/飞书推送都是异步的
        try:
            state.lead_service.submit(processed)
        except Exception as e:
            log.warning(f"实时线索打分异常: {e}")


async def on_connection_status(room_id: str, connected: bool, msg: str):
    """连接状态变化回调"""
    # 通过反向映射通知所有相关的 sec_id（解决 detector 更新 room_id 后旧 collector 找不到的问题）
    _notify_all_sec_ids_for_room(room_id, connected, msg)
    # 同时用原来的方式通知（保持兼容性）
    sid = _find_sec_user_id_by_room(room_id)
    if sid and sid in state.monitor_states:
        error_keywords = ["错误", "失败", "异常", "超时", "鉴权"]
        is_error = any(kw in msg for kw in error_keywords)
        state.monitor_states[sid]["status"] = "live" if connected else ("error" if is_error else "idle")
        state.monitor_states[sid]["error_message"] = msg if not connected and is_error else None
    online_count = sum(1 for v in state.monitor_states.values() if v.get("status") == "live")
    state.stats["online_rooms"] = online_count


# ============================================================
# 调度循环
# ============================================================

async def run_single_detection():
    """执行一次直播检测"""
    config = get_config()
    detector = state.detector
    if not detector:
        return
    
    accounts = [MonitorAccount(**acc.model_dump()) for acc in config.monitors 
                if acc.enabled]
    
    if not accounts:
        return
    
    results = await detector.batch_detect(accounts, stagger_delay=config.live_detection.interval / max(len(accounts), 1))
    
    for acc in accounts:
        sid = acc.sec_user_id
        info = results.get(sid)
        
        if sid not in state.monitor_states:
            _sync_monitor_states()
        
        st = state.monitor_states.get(sid)
        if st:
            st["last_check_time"] = datetime.now().isoformat()
        
        if info and info.status:
            room_id = info.room_id
            if not room_id:
                continue
            
            # 更新 room_id 到状态和配置
            if st:
                st["room_id"] = room_id
            
            # 如果还没在采集，启动采集
            if room_id not in state.collectors:
                await start_collection(room_id, sid, info.anchor_nickname)
            
        elif info and not info.status:
            # 未开播，如果之前有采集则停止
            room_id = (st.get("room_id", "") if st else "")
            if room_id in state.collectors:
                await stop_collection(room_id)


async def detection_loop():
    """开播检测主循环"""
    config = get_config()
    detector = state.detector
    if not detector:
        return
    
    log.info(f"开播检测已启动 (间隔: {config.live_detection.interval}s)")
    
    while True:
        try:
            await run_single_detection()
            config = get_config()
            await asyncio.sleep(config.live_detection.interval)
            
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.opt(exception=True).error(f"检测循环异常: {e}")
            await asyncio.sleep(30)


async def flush_loop():
    """数据库缓冲区刷写循环

    ⚠️ 写库失败必须**自己喊出来**（2026-12-14 实测）：
    那天从 11:27 起连续 6 小时刷写全报 "database is locked"，
    弹幕一条都进不了库 —— 而服务活着、网页正常、弹幕还在收，
    外面完全看不出异常。

    所以这里：连续失败 3 次 → **重建连接自愈** + 飞书红卡告警。
    """
    config = get_config()
    lock_fail = 0          # 连续写库失败次数
    lock_alerted_day = ""  # 哪天已经报过（防刷屏）
    while True:
        try:
            if state.db:
                count = await state.db.flush_buffer()
                if count > 0:
                    log.debug(f"刷写 {count} 条数据到数据库")
                if lock_fail:
                    log.info(f"✅ 刷写恢复正常（之前连续失败 {lock_fail} 次）")
                    lock_fail = 0
            await asyncio.sleep(config.storage.flush_interval)
        except asyncio.CancelledError:
            break
        except Exception as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                lock_fail += 1
                log.error(f"🚨 刷写失败：数据库被锁（连续第 {lock_fail} 次）: {e}")
                if lock_fail >= 3:
                    # 自愈：重建连接（把过期快照和挂着的语句一起丢掉）
                    ok = False
                    try:
                        ok = await state.db.reopen_connection()
                    except Exception as e2:
                        log.error(f"重建数据库连接异常: {e2}")
                    if ok:
                        log.warning("🔧 已重建数据库连接（写库应该恢复了）")
                        lock_fail = 0
                    # 告警：一天最多一次
                    day = datetime.now().strftime("%Y-%m-%d")
                    if (day != lock_alerted_day
                            and getattr(get_config().notify, "alert_db_locked", True)):
                        try:
                            from src.notify.alerts import notify_db_locked

                            sent, err = await notify_db_locked(
                                fail_count=max(3, lock_fail), error=str(e)
                            )
                            if sent:
                                lock_alerted_day = day
                                log.error("🚨 已发飞书告警：数据库写不进去了")
                            else:
                                log.error(f"🚨 写库失败告警没发出去: {err}")
                        except Exception as e3:
                            log.error(f"写库失败告警异常: {e3}")
            else:
                log.error(f"刷写循环异常: {e}")
            await asyncio.sleep(5)


async def ingest_stall_watchdog_loop():
    """「弹幕在收，但一条都没进库」→ 飞书告警

    为什么需要这个（2026-12-14 实测）
    --------------------------------
    那天写库坏了 6 小时，弹幕一直在收、一条都没进库。
    但之前那个「今天有弹幕却 0 线索」告警要求「今天聊天弹幕 ≥ 30 条」
    → **一条弹幕都没进来时它永远不报**。
    恰恰「完全没数据」是最严重的情况，却被判据挡在门外。

    新判据（精确，不会误报）：
      · 采集器还活着，而且最近这段时间**确实收到了聊天消息**
      · 但同一段时间**入库 0 条**
    → 卡在「收到 → 入库」这一段。

    「没开播」不会命中（收不到消息 → 第一条就不满足）。
    """
    from src.config import get_config

    await asyncio.sleep(180)          # 启动后先缓一会儿
    hits = 0
    last_alert_day = ""
    last_total = -1
    last_max_id = 0
    while True:
        try:
            cfg = get_config()
            if not getattr(cfg.notify, "alert_ingest_stalled", True):
                await asyncio.sleep(600)
                continue

            # 采集器累计收到的聊天消息数
            total = 0
            for c in list(state.collectors.values()):
                try:
                    total += int(c._stats.get("chat_count", 0) or 0)
                except Exception:
                    continue
            if last_total < 0:
                last_total = total
            received = max(0, total - last_total)
            last_total = total

            # 这次检查期间**真正新写进库**的聊天弹幕行数
            #
            # ⚠ 用自增 id 判，不用 collected_at：
            # 积压数据补写时 collected_at 是当初采集的时间（旧的），
            # 按时间戳算会误判成「没入库」。
            inserted = 0
            try:
                cur = await state.db._db.execute(
                    "SELECT MAX(id) FROM live_comments")
                row = await cur.fetchone()
                await close_cursor(cur)
                max_id = int(row[0]) if row and row[0] is not None else 0
                if last_max_id == 0:
                    last_max_id = max_id
                elif max_id > last_max_id:
                    cur = await state.db._db.execute(
                        "SELECT COUNT(*) FROM live_comments "
                        "WHERE id > ? AND message_type = 'WebcastChatMessage'",
                        [last_max_id],
                    )
                    row = await cur.fetchone()
                    await close_cursor(cur)
                    inserted = int(row[0]) if row else 0
                    last_max_id = max_id
            except Exception as e:
                log.warning(f"入库停滞看门狗查库失败: {e}")

            if received > 0 and inserted == 0:
                hits += 1
                day = datetime.now().strftime("%Y-%m-%d")
                log.warning(
                    f"⚠️ 入库停滞看门狗命中第 {hits} 次："
                    f"10 分钟内收到 {received} 条聊天消息，入库 0 条"
                )
                if hits >= 2 and day != last_alert_day:
                    from src.notify.alerts import notify_ingest_stalled

                    ok, err = await notify_ingest_stalled(received, 10)
                    if ok:
                        log.error(f"🚨 已发飞书告警：弹幕在收但一条都没进库")
                        last_alert_day = day
                    else:
                        log.error(f"🚨 入库停滞告警发送失败: {err}")
            else:
                if hits:
                    log.info("✅ 入库停滞看门狗恢复正常")
                hits = 0
            await asyncio.sleep(600)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"入库停滞看门狗异常: {e}")
            await asyncio.sleep(600)


async def contact_sync_loop():
    """定期对账「联系方式」：本地有电话、飞书表里是空的 → 补进去

    为什么需要这个（2026-12-13 实测）
    --------------------------------
    电话是最值钱的线索，但销售看的是**飞书表**的「联系方式」列。
    以前写这一列只有触达 worker 顺手做（写失败只记一行日志），
    而回填脚本只写本地库 → 22 个电话里有 **2 个**从没进过飞书表，
    销售根本不知道这些客户留过电话。

    这里定期对账：
      · 只补**飞书里是空的**（销售手工改过的号码不动）
      · 幂等（飞书里有了就不写）
      · 失败只记日志，不影响别的任务
    """
    config = get_config()
    await asyncio.sleep(90)          # 启动后先缓一会儿，别跟启动期抢资源
    # ⚠️ 不用 `or 默认值` 那个写法 —— 0 会被吞成默认值（这坑踩过）
    iv = int(getattr(config.notify, "contact_sync_interval_minutes", 30))
    if iv <= 0:
        iv = 30
    interval = iv * 60

    while True:
        try:
            from src.notify.bitable import get_bitable_writer
            from src.notify.contact_sync import reconcile_contacts

            if not get_config().notify.bitable_enabled:
                log.info("[联系方式对账] 多维表格没开，跳过")
                return
            writer = get_bitable_writer(get_config())
            result = await reconcile_contacts(
                db=state.db, writer=writer, log_func=log.info
            )
            if result.get("missing"):
                log.warning(
                    f"📞 联系方式对账：飞书端缺 {result['missing']} 条，"
                    f"已补 {result.get('fixed', 0)} 条，失败 {result.get('failed', 0)} 条"
                )
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error(f"[联系方式对账] 异常: {e}")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break


async def bitable_pull_loop():
    """定期把飞书表里销售改过的状态拉回本地

    「处理状态」「触达状态」是双向字段：销售在飞书表里改状态，
    本地网页线索中心也要能看到，否则两边会打架。

    拉取是「软」的——只在本地状态相对上次同步没变过时才采纳飞书的值，
    不会覆盖本地运营刚做的修改。
    """
    config = get_config()
    # 启动后先等一会儿，别跟启动期的采集抢资源
    await asyncio.sleep(60)
    interval = max(60, getattr(config.notify, "bitable_pull_interval_minutes", 5) * 60)

    while True:
        try:
            from src.intelligence.lead_service import pull_bitable_status

            result = await pull_bitable_status(db=state.db, config=get_config())
            if result.get("error"):
                log.debug(f"[多维表格] 回拉状态跳过: {result['error']}")
            else:
                log.info(
                    f"[多维表格] 状态回拉：{result.get('updated', 0)} 条更新，"
                    f"{result.get('skipped', 0)} 条跳过"
                )
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error(f"[多维表格] 回拉状态异常: {e}")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break


async def start_collection(room_id: str, sec_id: str, anchor_name: str):
    """为指定直播间启动采集"""
    if room_id in state.collectors:
        return

    config = get_config()

    # 获取账号特定的 WebSocket URL 和监控名称
    ws_url = None
    monitor_name = ""
    for acc in config.monitors:
        if acc.sec_user_id == sec_id:
            ws_url = acc.websocket_url if acc.websocket_url else None
            monitor_name = acc.name
            break

    # 状态变化回调
    def on_status_change(connected: bool, msg: str):
        if connected:
            state.monitor_states[sec_id]["status"] = "live"
            state.monitor_states[sec_id]["error_message"] = None
        else:
            # 区分正常下播和异常：消息中包含"错误"/"失败"/"异常"等才标记为error
            error_keywords = ["错误", "失败", "异常", "超时", "鉴权"]
            is_error = any(kw in msg for kw in error_keywords)
            new_status = "error" if is_error else "idle"
            # 更新当前 sec_id
            state.monitor_states[sec_id]["status"] = new_status
            state.monitor_states[sec_id]["error_message"] = msg if is_error else None
            # 也更新所有共用同一 collector room_id 的其他 sec_id
            # 注意：collector.disconnect() 会清理 _collector_room_to_sec_ids，
            # 所以这里用传入的 room_id 查找（如果还有映射的话）
            collector_room = None
            for rid, sids in state._collector_room_to_sec_ids.items():
                if sec_id in sids:
                    collector_room = rid
                    break
            if collector_room:
                for other_sid in state._collector_room_to_sec_ids.get(collector_room, []):
                    if other_sid != sec_id and other_sid in state.monitor_states:
                        state.monitor_states[other_sid]["status"] = new_status
                        state.monitor_states[other_sid]["error_message"] = msg if is_error else None
                        state.monitor_states[other_sid]["viewer_count"] = 0
        # 更新在线直播间数
        state.stats["online_rooms"] = sum(1 for v in state.monitor_states.values() if v.get("status") == "live")
    
    # 在线人数更新回调
    def on_viewer_count_update(count: int, room_id: str = None):
        log.info(f"📊 在线人数回调触发: {monitor_name} -> {count}")
        # 【关键修复】只取更大的值，避免 RoomStatsMessage 的小数值覆盖 RoomUserSeqMessage 的真实人数
        current = state.monitor_states[sec_id].get("viewer_count", 0)
        if count >= current:
            state.monitor_states[sec_id]["viewer_count"] = count
            log.info(f"✅ 已更新 state.monitor_states[{sec_id}]['viewer_count'] = {count}")
            # 同时更新共用同一 collector room_id 的其他账号
            if room_id and room_id in state._collector_room_to_sec_ids:
                for other_sid in state._collector_room_to_sec_ids[room_id]:
                    if other_sid != sec_id and other_sid in state.monitor_states:
                        state.monitor_states[other_sid]["viewer_count"] = count
        else:
            log.debug(f"⏭️ 忽略较小的人数 {count}（当前 {current}）")
    
    # 连错房间回调（2026-12-01 加）
    def on_room_mismatch(reason: str):
        """采集器发现「这个直播间根本不是卖车的」→ 停 + 飞书告警

        2026-11-30 实测踩过：采集器连到了**王者荣耀直播间**，
        游戏弹幕被当成自家直播间的弹幕收了 7893 条，
        109 条变成线索、46 条已经对外发了留言/私信。
        这种事**必须让人知道**，不能只在日志里悄悄发生。
        """
        log.error(f"🚨 [{monitor_name}] 直播间主题不符：{reason}")
        try:
            state.monitor_states[sec_id]["status"] = "idle"
            state.monitor_states[sec_id]["error_message"] = "房间主题不符（不是卖车的直播间）"
        except Exception:
            pass
        try:
            asyncio.create_task(_notify_room_mismatch(monitor_name, reason))
        except Exception as e:
            log.error(f"发起房间主题不符告警失败: {e}")
        # 立刻停掉这个房间的采集（别再收垃圾弹幕）
        try:
            asyncio.create_task(stop_collection(room_id))
        except Exception as e:
            log.error(f"停止异常房间采集失败: {e}")

    collector = LiveCollector(
        on_comment=on_new_comment,
        on_status_change=lambda c, m: on_status_change(c, m),
        on_viewer_count_update=lambda c, rid=None: on_viewer_count_update(c, rid),
        on_stop_requested=lambda: stop_collection(room_id),
        on_room_mismatch=lambda m: on_room_mismatch(m),
        monitor_name=monitor_name,
        anchor_name=anchor_name,
        anchor_id=sec_id,
    )

    success = await collector.connect(room_id, _get_effective_cookie(), ws_url_override=ws_url)
    if success:
        state.collectors[room_id] = collector
        # 注册 collector room_id → sec_id 的反向映射
        if room_id not in state._collector_room_to_sec_ids:
            state._collector_room_to_sec_ids[room_id] = []
        if sec_id not in state._collector_room_to_sec_ids[room_id]:
            state._collector_room_to_sec_ids[room_id].append(sec_id)
        # 【修复】同步 room_id 到 monitor_states，否则首页表格不显示房间号
        if sec_id in state.monitor_states:
            state.monitor_states[sec_id]["room_id"] = room_id
            state.monitor_states[sec_id]["status"] = "live"
            state.monitor_states[sec_id]["error_message"] = None
        log.info(f"✅ 启动采集: 直播间 {room_id} ({anchor_name})")


async def stop_collection(room_id: str):
    """停止指定直播间的采集"""
    collector = state.collectors.pop(room_id, None)
    # 清理反向映射
    if room_id in state._collector_room_to_sec_ids:
        del state._collector_room_to_sec_ids[room_id]
    if collector:
        await collector.disconnect()
        log.info(f"⏹️ 停止采集: 直播间 {room_id}")


def _find_sec_user_id_by_room(room_id: str) -> str | None:
    """通过 room_id 找到对应的 sec_user_id（优先从 collector 反向映射查找）"""
    # 优先从 collector 反向映射查找（解决 detector 更新 room_id 后旧 collector 找不到 sec_id 的问题）
    if room_id in state._collector_room_to_sec_ids:
        sids = state._collector_room_to_sec_ids[room_id]
        if sids:
            return sids[0]
    # 回退：从 monitor_states 查找
    for sid, st in state.monitor_states.items():
        if st.get("room_id") == room_id:
            return sid
    return None


def _notify_all_sec_ids_for_room(room_id: str, connected: bool, msg: str):
    """通知所有使用该 collector room_id 的 sec_id"""
    sids = state._collector_room_to_sec_ids.get(room_id, [])
    for sid in sids:
        if sid in state.monitor_states:
            error_keywords = ["错误", "失败", "异常", "超时", "鉴权"]
            is_error = any(kw in msg for kw in error_keywords)
            state.monitor_states[sid]["status"] = "live" if connected else ("error" if is_error else "idle")
            state.monitor_states[sid]["error_message"] = msg if not connected and is_error else None
    # 更新在线直播间数
    online_count = sum(1 for v in state.monitor_states.values() if v.get("status") == "live")
    state.stats["online_rooms"] = online_count


# ============================================================
# Web UI 页面路由
# ============================================================

@ui.page("/")
def index_page():
    """首页 / 仪表盘"""
    create_app_header(active_page="dashboard")
    create_dashboard(state.monitor_states, state.stats)


@ui.page("/monitor")
def monitor_page():
    """监控管理页面"""
    create_app_header(active_page="monitor")
    
    from src.config import MonitorItem
    
    def on_add(name, sec_id):
        config = get_config()
        new_acc = MonitorItem(name=name, sec_user_id=sec_id, enabled=True)
        config.monitors.append(new_acc)
        save_config(config)
        reload_config()
        _sync_monitor_states()
    
    def on_delete(sec_id):
        config = get_config()
        config.monitors = [a for a in config.monitors if a.sec_user_id != sec_id]
        save_config(config)
        reload_config()
        state.monitor_states.pop(sec_id, None)
    
    def on_toggle(sec_id, enabled):
        config = get_config()
        for acc in config.monitors:
            if acc.sec_user_id == sec_id:
                acc.enabled = enabled
                break
        save_config(config)
        reload_config()
        if sec_id in state.monitor_states:
            state.monitor_states[sec_id]["enabled"] = enabled
    
    def on_update(sec_id, new_name, new_tags):
        """编辑账号后同步运行时状态"""
        if sec_id in state.monitor_states:
            state.monitor_states[sec_id]["name"] = new_name
    
    async def on_manual_detect():
        """手动触发一次检测"""
        ui.notify("开始检测直播状态...", type="info")
        try:
            await run_single_detection()
            ui.notify("检测完成", type="positive")
        except Exception as e:
            log.error(f"手动检测失败: {e}")
            ui.notify(f"检测失败: {e}", type="negative")
    
    create_monitor_page(on_add, on_delete, on_toggle, on_manual_detect, on_update)


@ui.page("/danmaku")
def danmaku_page():
    """实时弹幕大屏"""
    create_app_header(active_page="danmaku", immersive=True)
    
    rooms = list(set(st.get("room_id", "") for st in state.monitor_states.values() if st.get("room_id")))
    create_danmaku_page(rooms)


@ui.page("/video_scrape")
def video_scrape_page():
    """视频评论抓取页面"""
    create_app_header(active_page="video_scrape")
    create_video_scrape_page(state.task_manager)


@ui.page("/wordcloud")
def wordcloud_page():
    """词云分析页面"""
    create_app_header(active_page="wordcloud")
    create_wordcloud_page()


@ui.page("/data")
def data_page():
    """数据浏览与导出"""
    create_app_header(active_page="data")
    
    def on_export(filepath):
        pass  # 可扩展：通知用户下载
    
    create_data_page(on_export)


@ui.page("/leads")
def leads_page():
    """线索中心 — 购车意向线索池 + 抖音触达队列"""
    create_app_header(active_page="leads")

    create_lead_page()


@ui.page("/outreach")
def outreach_page():
    """抖音触达控制台 — 搜抖音号 + 作品留言"""
    create_app_header(active_page="outreach")

    create_outreach_page()


@ui.page("/config")
def config_page():
    """配置管理页面"""
    create_app_header(active_page="config")
    
    create_config_page()


@ui.page("/logs")
def logs_page():
    """日志查看页面"""
    create_app_header(active_page="logs")
    create_log_page()


@ui.page("/service")
def service_page():
    """服务管理页面"""
    create_app_header(active_page="service")
    create_service_page()


# ============================================================
# 主入口
# ============================================================

def main():
    """应用主函数"""
    config = get_config()
    
    # 注册启动/关闭回调
    app.on_startup(on_startup)
    app.on_shutdown(on_shutdown)

    # NiceGUI 初始化
    ui.run(
        title="Douyin PPP - 抖音评论抓取工具",
        port=config.app.port,
        host=config.app.host,
        reload=False,
        show=True,
        favicon="🎯",
        dark=False,  # 默认亮色，由主题切换按钮控制
        viewport="width=device-width, initial-scale=1",
        storage_secret="douyin-ppp-secret-2024",
    )


async def _notify_room_mismatch(monitor_name: str, reason: str) -> None:
    """连错直播间 → 飞书群机器人红卡片（2026-12-01 加）

    为什么必须发：
    2026-11-30 实测，采集器连到了**王者荣耀直播间**，
    游戏弹幕被当成自家直播间的弹幕收了 7893 条，
    其中 109 条变成线索，**46 条已经对外发了留言/私信**（给游戏玩家发汽车广告）。
    这种事如果只在日志里发生，用户永远不会知道，只能等发现线索不对时去查。
    """
    try:
        from src.config import get_config
        from src.notify.feishu import FeishuNotifier

        n = get_config().notify
        if not (getattr(n, "risk_webhook_enabled", False)
                and (getattr(n, "risk_webhook_url", "") or "").strip()):
            log.warning("没配飞书通知渠道，房间主题不符只能记日志")
            return
        notifier = FeishuNotifier(
            webhook_url=n.risk_webhook_url,
            secret=getattr(n, "risk_webhook_secret", "") or "",
        )
        await notifier.send_risk_card(
            title="🚨 抓错直播间了：已停止采集",
            reason=(
                f"账号 **{monitor_name}** 这次连到的直播间**根本不是卖车的**"
                f"（{reason}）。\n\n"
                f"这个房间的弹幕已经**全部丢弃**，不会变成线索，"
                f"也不会再给里面的人发任何留言。"
            ),
            steps=(
                "**这不是账号被限流，也不是验证码**，不用扫码登录。\n"
                "是「找直播间」这一步找错了房间（抖音页面上的第一个直播链接\n"
                "不一定是这个账号自己的）。\n\n"
                "怎么办：\n"
                "1. 不用管，系统已经停掉这个房间，等下轮检测重新找\n"
                "2. 如果反复出现同一个房间串号，告诉我，我去修「找直播间」的逻辑\n"
                "3. 已经收进来的脏线索我会清掉（不会去骚扰那些人）"
            ),
            at_open_id=(getattr(n, "risk_at_open_id", "") or "").strip(),
            who=f"账号 {monitor_name}",
        )
    except Exception as e:
        log.error(f"房间主题不符飞书告警失败: {e}")


def _judge_blind(rendered: int, degraded: int, verify: int) -> tuple[bool, str]:
    """判断这一轮检测算不算「盲」（返回：是否盲 + 盲的类型）

    ⚠⚠ **半瞎也算故障**（2026-12-15 修）：
    旧逻辑是「只要有 1 个账号看得见就当没事」
    （``if rendered > 0: return``）。后果很具体：

      · 其余降级账号的门店**根本不会启动采集** → 那些弹幕全丢
      · 而且**一声不吭**：日志上照样有「检测到直播」，看着一切正常
      · 更糟：提前 return 让底下的**自愈（重建 profile 副本）也不跑**
        → 降级一直不解除

    12-15 实测：17 个监控账号里 16 个降级，就因为有 1 个看得见，
    整个自检链路一声不吭，弹幕停了一整天。

    类型：
      · ``partial``  —— 半瞎：还有账号看得见，但 ≥2 个账号降级/验证
      · ``verify``   —— 全盲 + 撞了验证码中间页（要人工过）
      · ``degraded`` —— 全盲 + 被限流降级（能自己修）
      · ``unknown``  —— 全盲 + 看不出来源
    """
    invisible = degraded + verify
    if rendered > 0:
        # 阈值 2：1 个可能是偶发抖动（限流按 profile 目录记），
        # ≥2 个就是稳定故障 → 那些门店的弹幕正在丢
        if invisible >= 2:
            return True, "partial"
        return False, ""
    if verify and not degraded:
        return True, "verify"
    if degraded and not verify:
        return True, "degraded"
    if verify:
        return True, "verify"          # 验证优先（验证更致命）
    return True, "unknown"


async def _notify_blind(recovered: bool, rendered: int = 0, total: int = 0,
                        verify_page: bool = False, no_room: int = 0,
                        degraded: bool = False, partial: bool = False,
                        invisible: int = 0) -> None:
    """检测器自检结果 → 飞书群机器人。

    盲了 = 红卡片 + @你（手机强提醒）；恢复了 = 绿卡片（不 @）。

    为什么必须发这张卡：检测器瞎掉的时候，**弹幕采集是静默停摆**的 ——
    日志上只有「未检测到直播」，看起来跟「今天门店没开播」一模一样。
    2026-11-14 就是这样白丢了一整天的弹幕，没人收到任何提示。

    ``verify_page``：是不是撞了「验证码中间页」。
    这跟「登录态过期」完全是两回事 ——
    前者要人工**过一次验证**（拖拼图/扫码），后者要**重新登录**。
    说错了用户就会去干没用的事。

    ``degraded``：是不是被**限流降级**了（主页变成「用户不存在」壳页）。
    这个跟验证页也不同：降级是「我们被限速了」，
    程序能靠重建 profile + 降频自己恢复，人不用管。
    """
    try:
        from src.config import get_config
        from src.notify.feishu import FeishuNotifier

        cfg = get_config()
        n = cfg.notify
        if not (getattr(n, "risk_webhook_enabled", False)
                and (getattr(n, "risk_webhook_url", "") or "").strip()):
            return
        notifier = FeishuNotifier(
            webhook_url=n.risk_webhook_url,
            secret=getattr(n, "risk_webhook_secret", "") or "",
        )
        at = (getattr(n, "risk_at_open_id", "") or "").strip()
        if recovered:
            ok, err = await notifier.send_info_card(
                title="✅ 直播检测已恢复",
                lines=[
                    f"现在能看见 **{rendered}/{total}** 个门店账号了，弹幕采集已恢复。",
                    "（之前是登录态过期或抖音弹了验证页，检测器看不见直播间）",
                ],
                at_open_id=at,
            )
        else:
            if partial:
                title = "🚨 一半门店看不见：这些直播间的弹幕收不到"
                reason = (
                    f"连续 2 轮检测，**{total}** 个门店账号里有 **{invisible}** 个看不见"
                    f"（主页被降级成「用户不存在」壳页），只有 {rendered} 个还看得见。\n\n"
                    f"看不见 = 检测不到在播 → **采集器不会启动** → "
                    f"这些门店开播时**弹幕一条都收不到**，也不会有线索。\n\n"
                    f"⚠️ **半瞎比全瞎更难发现**：日志上照样有「检测到直播」，"
                    f"看起来一切正常，丢的却是**一部分门店**的整场直播。"
                )
                steps = (
                    "1. 这个通常是**被限流降级**了（主页变成「用户不存在」壳页）\n"
                    "2. 程序会**自动重建检测用的浏览器副本**来解除"
                    "（限流是按 profile 目录记的，重建就有效）\n"
                    "3. 如果重建还不行，可能撞上了**人工验证页** —— "
                    "网页「抖音触达」→ 橙色提示条 →「打开浏览器窗口」看一眼\n"
                    "4. 恢复后程序会发绿色卡片告诉你"
                )
                note = "—— 这些门店的弹幕正在丢，我会先自己修，修不好再叫你"
            elif verify_page:
                title = "🚨 抖音弹了验证页：弹幕采集已经停摆"
                reason = (
                    f"连续 2 轮检测，**{total}** 个门店账号一个都看不见，"
                    f"页面标题是「**验证码中间页**」——"
                    f"抖音给这个账号弹了**人工验证**，不是登录态过期。\n\n"
                    f"这段时间**开播的直播间弹幕一条都收不到**，也不会有线索。"
                )
                steps = (
                    "1. 回到网页「抖音触达」点橙色提示条里的「**打开浏览器窗口**」\n"
                    "2. 在那个窗口里按抖音的提示过验证：\n"
                    "   · **拼图滑块**——把拼图块拖到缺口上\n"
                    "   · **扫码验证**——用抖音 App 扫\n"
                    "3. 验证完**自动接着跑**，不用再点「继续」\n\n"
                    "（这不是账号被限流，也不是登录问题，别去重新扫码登录）"
                )
                note = "—— 弹幕采集停摆了，过一次验证就能自动恢复"
            elif no_room:
                title = "🚨 看得见在播，却连不上直播间：弹幕采集停摆"
                reason = (
                    f"连续 2 轮检测，有 **{no_room}** 个账号判定**正在直播**，"
                    f"但拿不到直播间号（room_id）→ 采集器起不来。\n\n"
                    f"这段时间**开播的直播间弹幕一条都收不到**，也不会有线索。\n"
                    f"（账号本身是好的、也没被限流，是抖音把浏览页面挡了）"
                )
                steps = (
                    "1. 打开**触达用的那个 Edge 浏览器**看一眼抖音首页\n"
                    "   ——如果弹了**验证/滑块**，过一下就好\n"
                    "2. 过完验证后程序每 15 分钟会自动同步一次登录态\n"
                    "3. 恢复后程序会发绿色卡片告诉你"
                )
                note = "—— 弹幕采集停摆了，过一次验证就能自动恢复"
            else:
                title = "🚨 直播检测失灵：弹幕采集已经停摆"
                reason = (
                    f"连续 2 轮检测，**{total}** 个门店账号一个都看不见。\n"
                    f"两种可能：\n"
                    f"· **登录态过期**（抖音接口返回空）\n"
                    f"· **抖音把这个会话的浏览挡住了**（主页显示「用户不存在」、"
                    f"首页弹「验证码中间页」）\n\n"
                    f"这段时间**开播的直播间弹幕一条都收不到**，也不会有线索。"
                )
                steps = (
                    "1. 打开**触达用的那个 Edge 浏览器**（网页「抖音触达」→ 橙色提示条 →"
                    "「打开浏览器窗口」）\n"
                    "2. 看抖音首页：\n"
                    "   · 弹了**验证码/滑块** → 过一次验证就行（不是登录问题）\n"
                    "   · 显示**登录页** → 重新扫码登录\n"
                    "3. 弄完程序每 15 分钟会自动同步一次登录态，恢复后发绿色卡片告诉你"
                )
                note = "—— 弹幕采集停摆了，过一次验证或重新登录就能恢复"
            ok, err = await notifier.send_risk_card(
                title=title,
                reason=reason,
                steps=steps,
                at_open_id=at,
                at_note=note,
            )
        log.info(f"[检测自检] 飞书通知已发送: ok={ok} err={err}")
    except Exception as e:
        log.warning(f"[检测自检] 发飞书通知失败: {e}")


async def zero_lead_watchdog_loop():
    """看门狗：「今天有弹幕却一条线索都没有」→ 飞书告警

    每 10 分钟查一次。判据（不是「线索数=0」，那个晚上不开播也会命中）：

        今天的**聊天弹幕**数 ≥ 阈值   且   今天新建线索数 == 0

    防抖：
      · 连续 2 次检查都命中才报（避免某个瞬间的抖动）
      · 一天最多报一次（报完就记住当天报过了）
      · 「报过」的状态放在内存里 —— 服务重启后会重新开始计数，
        但一天最多报一次这个约束也一起重置了，重启后如果还坏着，
        再报一次是合理的（重启本来就把状态清了）

    ⚠️ **看门狗自己瞎了也要报**（2026-12-13 加）：
    查库失败**绝不能**当成「今天没弹幕」——那样看门狗永远不报警，
    等于「专门发现故障的东西，自己坏了也不吭声」。
    所以连续失败 3 次（约 30 分钟）就发红色卡片 + @。

    为什么不放 DB：这是个「当前状态」而不是「历史事实」，
    重启后重新判断比读旧记录更准。
    """
    from src.config import get_config

    hits = 0
    last_alert_day = ""
    blind_hits = 0            # 看门狗自己连续查库失败的次数
    blind_alerted_day = ""    # 哪天已经报过「看门狗瞎了」
    while True:
        try:
            await asyncio.sleep(600)
            cfg = get_config()
            if not getattr(cfg.notify, "alert_zero_leads", True):
                continue
            min_chats = int(getattr(cfg.notify, "alert_zero_leads_min_chats", 30) or 30)

            try:
                chat_count, lead_count = await _count_today_chats_and_leads()
            except Exception as e:
                # 查不到 = 看门狗瞎了，**不是**「今天没弹幕」
                blind_hits += 1
                log.error(f"🚨 零线索看门狗查库失败（连续第 {blind_hits} 次）: {e}")
                if (blind_hits >= 3
                        and getattr(cfg.notify, "alert_watchdog_blind", True)):
                    day = datetime.now().strftime("%Y-%m-%d")
                    if day != blind_alerted_day:
                        from src.notify.alerts import notify_watchdog_blind

                        ok, err = await notify_watchdog_blind(
                            fail_count=blind_hits, error=str(e)
                        )
                        if ok:
                            log.error(
                                f"🚨 已发飞书告警：看门狗自己查不到数据"
                                f"（连续 {blind_hits} 次）"
                            )
                            blind_alerted_day = day
                        else:
                            log.error(f"🚨 看门狗失效告警发送失败: {err}")
                continue

            # 查成功了 → 看门狗重新看得见了
            if blind_hits:
                log.info("✅ 零线索看门狗恢复正常（之前查库失败）")
                blind_hits = 0

            if chat_count >= min_chats and lead_count == 0:
                hits += 1
                day = datetime.now().strftime("%Y-%m-%d")
                log.warning(
                    f"⚠️ 零线索看门狗命中第 {hits} 次："
                    f"今天聊天弹幕 {chat_count} 条，但线索 0 条（阈值 {min_chats}）"
                )
                if hits >= 2 and day != last_alert_day:
                    from src.notify.alerts import notify_no_leads_today

                    ok, err = await notify_no_leads_today(chat_count, min_chats)
                    if ok:
                        log.error(f"🚨 已发飞书告警：今天 {chat_count} 条弹幕、0 条线索")
                        last_alert_day = day
                    else:
                        log.error(f"🚨 零线索告警发送失败: {err}")
            else:
                if hits:
                    log.info("✅ 零线索看门狗恢复正常")
                hits = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"零线索看门狗异常: {e}")


def _judge_outreach_stalled(
    queued: int,
    since_last_success_seconds: int,
    in_progress_seconds: int = 0,
    waiting_human: bool = False,
    stall_minutes: int = 30,
    batch_progressing: bool = False,
) -> bool:
    """判「触达通道卡住了」—— 纯函数，可单测

    判据：
      · 队列里有货（queued > 0）
      · 且下面**任一**成立：
          · 「距上次**跑完**一条」超过阈值
          · 「当前这条**处理了**多久」超过阈值
            （第一条就卡死时，「上次跑完」永远是 0，光看它判不出来）

    ⚠ 为什么看「跑完」而不是「开始」：
      一条卡住的线索会一直占着「开始」那个时间点，
      那个值看着一直很新，实际早就停摆 6 天了。

    ⚠ 从来没跑完过（刚启动、队列刚有货）→ 不算卡住。

    ⚠ 正在等人工验证（抖音要求本人操作，用户在扫码）→ **不算卡死**。

    ⚠ 批量触达正在**有进展**（2026-12-23 加）：
      批量和即时共用同一个浏览器 → 批量在跑的时候即时触达只能排队，
      这是**正常**的（不是卡死）→ 不算卡住。
      （真卡住的情况由 ``_judge_batch_stalled`` 负责判。）
    """
    if waiting_human:
        return False
    if batch_progressing:
        return False
    if queued <= 0:
        return False
    limit = max(1, int(stall_minutes)) * 60
    if since_last_success_seconds >= limit:
        return True
    if in_progress_seconds >= limit:
        return True
    return False


def _judge_batch_stalled(
    batch_running: bool,
    since_progress_seconds: int = 0,
    waiting_human: bool = False,
    stall_minutes: int = 30,
) -> bool:
    """判「批量触达这一轮卡住了」—— 纯函数，可单测

    为什么要有这个（2026-12-23 实测）
    ------------------------------
    批量触达的一轮是**串行**的：某条线索的浏览器请求不返回 →
    整轮就停在那条上不动了（实测 22:08 挂到 02:0x，**3.5 小时一条没发**）。

    而已有的两个判据都看不出来：
      · 「距上次**跑完**」—— 那一轮压根没跑完，这个值永远是旧的
      · 即时触达的「跑完了」时间戳 —— 被「已有触达任务在跑」一直刷新
        （每 30 秒试一次，每次都算「跑完了」）→ 永远判不出卡死

    判据：
      · 有一轮在跑（batch_running）
      · 且「距上次**有进展**」超过阈值
      · 且不是在等人工扫码（waiting_human）
    """
    if waiting_human:
        return False
    if not batch_running:
        return False
    limit = max(1, int(stall_minutes)) * 60
    return int(since_progress_seconds or 0) >= limit


def _compute_outreach_health(
    *,
    queued: int,
    since_success: int,
    in_progress: int,
    waiting_human: bool,
    stall_minutes: int,
    batch_stall_minutes: Optional[int] = None,
    batch_running: bool = False,
    batch_since_progress: int = 0,
    batch_current: str = "",
    running: bool = False,
    in_progress_lead: str = "",
    last_lead: str = "",
    last_error: str = "",
    stuck_leads: int = 0,
    session_error: str = "",
    session_blocked_seconds: int = 0,
) -> dict:
    """把触达通道的状态算成一个字典 —— 纯函数，可单测

    ⚠ 为什么要抽出来（2026-12-23）：
    之前「批量卡住」和「通道卡住」两个判据是**分两处**算的，
    而且 ``_judge_outreach_stalled`` 要用 ``batch_stalled`` 做豁免 ——
    一旦有人把两行的顺序调换（或加日志时插错位置），
    看门狗循环就会抛 NameError → **整个循环静默死掉**，
    页面上的「触达停滞检测」从此再也不工作。
    抽成一个函数 → 只算一次、只算对一次、可被单测覆盖。

    ⚠ ``batch_stall_minutes`` 必须和 ``stall_minutes`` **分开**（2026-12-24）：
    即时通道的阈值会被「等人扫码的时长 +5」顶上去（35 分钟），
    那是给「单条硬超时」兜底的；
    批量那一轮没有单条硬超时，而且等人工时 ``waiting_human`` 已经豁免 ——
    跟着用 35 分钟的话，每次卡死都要白扔 35 分钟。
    """
    if batch_stall_minutes is None:
        batch_stall_minutes = stall_minutes
    batch_stalled = _judge_batch_stalled(
        batch_running, batch_since_progress, waiting_human, batch_stall_minutes
    )
    stalled = _judge_outreach_stalled(
        queued, since_success, in_progress, waiting_human, stall_minutes,
        batch_progressing=(batch_running and not batch_stalled),
    )
    return {
        "ts": int(time.time()),
        "queued": queued,
        "since_last_success_seconds": since_success,
        "in_progress_seconds": in_progress,
        "in_progress": str(in_progress_lead or ""),
        "waiting_human": waiting_human,
        "stalled": stalled,
        "running": running,
        "last_lead": str(last_lead or ""),
        "last_error": str(last_error or ""),
        "stuck_leads": stuck_leads,
        # ---- 会话级故障（2026-12-23）----
        #
        # 通道坏了（浏览器起不来 / 平台降级 / 实例泄漏）时，
        # 队列可能是空的（线索都被退回 pending 了）→ 看门狗的
        # 「队列有货 + 一段时间没发出去」判据**判不出来**。
        # 这个字段让独立健康检查能看见「通道在退避中」，
        # 并据此重启服务（重启能清掉泄漏的浏览器实例）。
        "session_error": str(session_error or ""),
        "session_blocked_seconds": int(session_blocked_seconds or 0),
        # ---- 批量触达这一轮的进展（2026-12-23）----
        "batch_running": batch_running,
        "batch_since_progress_seconds": batch_since_progress,
        "batch_current": str(batch_current or ""),
        "batch_stalled": batch_stalled,
    }


async def outreach_stall_watchdog_loop():
    """看门狗：「触达通道卡住了」→ 飞书告警 + 自动复位卡住的线索

    为什么需要这个（2026-12-22 实测）
    --------------------------------
    12-16 19:55 有一条线索卡在「搜人」那一步（浏览器请求没返回），
    而即时触达的消费者是**串行**的（一次一条）→
    这一条挂住，后面 339 条全堵在队列里，**整整 6 天一条也没发出去**。

    而外面完全看不出异常：
      · 服务进程活着、网页能打开
      · 健康检查只看端口 → 端口通着
      · 网页上「即时触达：运行中」→ 看着像好的
      · 队列满了也只是「丢最老的一条」，没人喊

    判据（两个都满足才算卡住，避免误报）：
      · 队列里有货（queued > 0）
      · 且「距上次**跑完**一条」超过阈值（默认 30 分钟）
        —— 只看「距上次开始」不够：一条卡住的线索会一直占着「开始」，
        那个值看着一直很新，实际早就卡死了。

    动作：
      · 发飞书红卡 + @（30 分钟冷却，防刷屏）
      · 把卡在「搜索中/已定位」超过 1 小时的线索退回队列
        （这两个状态都不是终态，不退回去它们就永远没人管）
    """
    from src.config import get_config

    await asyncio.sleep(240)          # 启动后先缓一会儿
    last_alert_at = 0.0
    # 批量触达卡住的告警单独一份冷却（别和即时通道的互相压制）
    last_batch_alert_at = 0.0
    while True:
        try:
            cfg = get_config()
            # ⚠ 两个告警各有各的开关（2026-12-24）
            # 以前只有一个开关，批量那个跟着一起关/一起开 ——
            # 结果「关掉即时通道的告警」会**连批量卡死的告警也关掉**。
            alert_instant = bool(getattr(cfg.notify, "alert_outreach_stalled", True))
            alert_batch = bool(
                getattr(cfg.notify, "alert_outreach_batch_stalled", True))
            if not (alert_instant or alert_batch):
                continue

            from src.outreach.instant_trigger import get_instant_trigger

            it = get_instant_trigger()
            st = it.status()
            queued = int(st.get("queued") or 0)
            # 「距上次跑完一条」；从没跑完过（刚启动）按 0 算
            since_success = int(st.get("since_last_success_seconds") or 0)
            # 「当前这条处理了多久」—— 第一条就卡死时唯一能看出来的信号
            in_progress = int(st.get("in_progress_seconds") or 0)
            # 正在等人工验证（抖音要本人操作）→ 不算卡死
            waiting_human = False
            batch_running = False
            batch_since_progress = 0
            batch_current = ""
            try:
                from src.outreach.runner import get_outreach_runner

                runner_obj = get_outreach_runner()
                waiting_human = bool(runner_obj.waiting_human)
                # 批量触达这一轮的进展（2026-12-23 加）
                snap = runner_obj.progress_snapshot()
                batch_running = bool(snap.get("running"))
                batch_since_progress = int(snap.get("since_progress_seconds") or 0)
                batch_current = str(snap.get("current") or "")
            except Exception:
                batch_running = False
                batch_since_progress = 0
                batch_current = ""
            stall_min = int(getattr(cfg.notify, "alert_outreach_stalled_minutes", 30) or 30)
            # 阈值必须比「等人扫码」的时长大，否则会把合法的等待误报成卡死
            try:
                captcha_min = int(getattr(cfg.outreach, "captcha_wait_minutes", 0) or 0)
            except Exception:
                captcha_min = 0
            if captcha_min:
                stall_min = max(stall_min, captcha_min + 5)
            # 批量那一轮用**自己的**阈值（2026-12-24）：
            # 即时通道那个会被「扫码时长 +5」顶到 35 分钟，
            # 批量不需要（等人工时 waiting_human 已经豁免）——
            # 跟着用 35 分钟的话，每次卡死都要白扔 35 分钟。
            batch_stall_min = int(
                getattr(cfg.notify, "alert_outreach_batch_stalled_minutes", 8) or 8)

            # 卡在「搜索中/已定位」超过 1 小时的线索 → 退回队列
            stuck = await _release_stuck_outreach_leads(older_minutes=60)

            # 把触达通道的状态写成文件 —— 给**独立的**健康检查 job 看。
            #
            # 为什么（2026-12-22 实测教训）：
            # 这次故障里，应用内部的看门狗全都没报（它们盯的是采集侧），
            # 而「端口通着」也不代表触达通道是活的。
            # 独立的 job 读这个文件，就能在应用自己瞎了的时候喊人。
            #
            # ⚠ 两个判据在 ``_compute_outreach_health`` 里**一起算**
            #   （别在这儿拆开算 —— 顺序错一次 NameError 就让整个循环死掉）。
            health = _compute_outreach_health(
                queued=queued,
                since_success=since_success,
                in_progress=in_progress,
                waiting_human=waiting_human,
                stall_minutes=stall_min,
                batch_stall_minutes=batch_stall_min,
                batch_running=batch_running,
                batch_since_progress=batch_since_progress,
                batch_current=batch_current,
                running=bool(st.get("running")),
                in_progress_lead=str(st.get("in_progress") or ""),
                last_lead=str(st.get("last_lead") or ""),
                last_error=str(st.get("last_error") or ""),
                stuck_leads=stuck,
                session_error=str(st.get("session_error") or ""),
                session_blocked_seconds=int(st.get("session_blocked_seconds") or 0),
            )
            _write_outreach_health(health)
            batch_stalled = bool(health["batch_stalled"])
            stalled = bool(health["stalled"])

            if batch_stalled:
                # 批量这一轮卡住了 → 告警（独立健康检查会据此重启服务）
                if alert_batch and time.time() - last_batch_alert_at >= 1800:
                    last_batch_alert_at = time.time()
                    log.error(
                        f"🚨 批量触达卡住：这一轮已经 {batch_since_progress // 60} "
                        f"分钟没有进展（卡在：{batch_current or '（未知）'}）"
                    )
                    try:
                        from src.notify.alerts import notify_outreach_batch_stalled

                        ok, err = await notify_outreach_batch_stalled(
                            stuck_minutes=batch_since_progress // 60,
                            current=batch_current,
                        )
                        if ok:
                            log.error("🚨 已发飞书告警：批量触达卡住")
                        else:
                            log.error(f"🚨 批量触达卡住告警发送失败: {err}")
                    except Exception as e:
                        log.opt(exception=True).error(f"批量触达卡住告警异常: {e}")

            if not stalled:
                continue

            # 即时通道的告警开关单独管（2026-12-24）
            if not alert_instant:
                continue

            # ⚠ 批量卡住时，别再发一张「触达通道卡住」的卡（2026-12-24）
            #
            # 这两个告警是**同一个根因**：批量那一轮卡死 → 即时通道自然也发不出去。
            # 实测 10:03 一晚上连发两张卡，用户看到的是重复噪音。
            # 批量那张卡已经把「卡在处理哪条」「多久没进展」说得更清楚了。
            if batch_stalled:
                log.warning(
                    "ℹ️ 批量卡住已单独告警，这里不再重复发「触达通道卡住」"
                )
                continue

            if time.time() - last_alert_at < 1800:
                continue    # 30 分钟冷却，防刷屏
            last_alert_at = time.time()

            log.error(
                f"🚨 触达通道卡住：队列 {queued} 条，"
                f"距上次跑完 {since_success // 60} 分钟没动过"
            )
            try:
                from src.notify.alerts import notify_outreach_stalled

                ok, err = await notify_outreach_stalled(
                    queued=queued,
                    since_last_seconds=since_success,
                    stuck_leads=stuck,
                    # 第一条就卡住时「距上次跑完」是 0，
                    # 那就报「卡在处理哪条」，别报成空
                    last_lead=str(st.get("in_progress") or st.get("last_lead") or ""),
                    last_error=str(st.get("last_error") or ""),
                )
                if ok:
                    log.error("🚨 已发飞书告警：触达通道卡住")
                else:
                    log.error(f"🚨 触达停滞告警发送失败: {err}")
            except Exception as e:
                log.error(f"🚨 触达停滞告警异常: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"触达停滞看门狗异常: {e}")
        finally:
            # 睡在 finally 里：循环体里那些 `continue` 也会走到这里
            # （睡在末尾的话，continue 会跳过它 → 变成空转烧 CPU）。
            # 这样启动后第一个周期（约 4 分钟）就能写健康文件，
            # 独立健康检查 job 不用白等 9 分钟才发现「看门狗没动」。
            await asyncio.sleep(300)   # 每 5 分钟查一次


def _write_outreach_health(payload: dict) -> None:
    """把触达通道的状态写成文件（给独立的健康检查 job 读）

    ⚠ 写失败**不能**影响看门狗本身 —— 这里只记日志。
    """
    import json

    path = Path(__file__).resolve().parent / "data" / ".outreach_health"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:
        log.warning(f"写触达健康文件失败: {e}")


async def _release_stuck_outreach_leads(older_minutes: int = 60) -> int:
    """把卡在「搜索中/已定位」超过 N 分钟的线索退回待触达队列

    这两个状态都不是终态，而待触达队列只挑 pending/not_found ——
    卡在这里的线索就**永远没人管**（实测卡过 3 条出不来）。

    ⚠ 只复位「卡够久」的：正在跑的那条（status 刚写上去几秒）不能碰。
    """
    from src.storage.db_storage import get_db

    db = get_db()
    if not db or not getattr(db, "_db", None):
        return 0
    cur = await db._db.execute(
        "SELECT id FROM leads "
        "WHERE outreach_status IN ('searching','found') "
        "  AND updated_at < datetime('now','localtime', ?) ",
        [f"-{int(older_minutes)} minutes"],
    )
    rows = await cur.fetchall()
    await close_cursor(cur)
    ids = [int(r[0]) for r in rows if r and r[0] is not None]
    if not ids:
        return 0
    # 直接用 SQL 复位（不再开一条 store 连接，省事也省一次锁竞争）
    for lid in ids:
        try:
            await db._db.execute(
                "UPDATE leads SET outreach_status='pending', "
                "outreach_note='上一轮中断，超过 %d 分钟没动，已重新排队' "
                "WHERE id=? AND outreach_status IN ('searching','found')",
                [int(older_minutes), lid],
            )
        except Exception:
            continue
    try:
        await db._db.commit()
    except Exception:
        pass
    if ids:
        log.warning(
            f"♻️ 已把 {len(ids)} 条卡在「搜索中/已定位」的线索退回队列"
            f"（超过 {older_minutes} 分钟没动）"
        )
    return len(ids)


async def _count_today_chats_and_leads() -> tuple[int, int]:
    """今天（本地时区）的聊天弹幕数 + 新建线索数

    注意 collected_at 的格式有带 'T' 的也有带空格的，
    所以用 ``substr(replace(...))`` 统一成 'YYYY-MM-DD HH:MM:SS' 再比。

    ⚠️ **查不到就抛异常，不返回 0**（2026-12-13 加）：
    以前这里是 ``except: chats = 0`` —— 查库失败被当成「今天没弹幕」，
    于是看门狗**永远不会报警**。
    那就等于「专门用来发现故障的东西，自己坏了也不吭声」——
    跟 12-08 那次（异常被 except 吞掉、静默丢两天半）是同一类错。
    """
    from src.storage.db_storage import get_db

    db = get_db()
    if not db or not getattr(db, "_db", None):
        raise RuntimeError("数据库还没初始化，看门狗查不了")
    today = datetime.now().strftime("%Y-%m-%d")
    cur = await db._db.execute(
        "SELECT COUNT(*) FROM live_comments "
        "WHERE substr(replace(collected_at,'T',' '),1,10) = ? "
        "  AND message_type = 'WebcastChatMessage'",
        [today],
    )
    row = await cur.fetchone()
    await close_cursor(cur)
    chats = int(row[0]) if row else 0
    cur = await db._db.execute(
        "SELECT COUNT(*) FROM leads WHERE substr(created_at,1,10) = ?", [today]
    )
    row = await cur.fetchone()
    await close_cursor(cur)
    leads = int(row[0]) if row else 0
    return chats, leads


async def on_startup():
    """NiceGUI 启动后回调 — 初始化业务组件并启动调度"""
    await initialize()

    # 初始化 TaskManager
    state.task_manager = get_task_manager()

    # 启动调度任务
    loop = asyncio.get_event_loop()
    state._flush_task = loop.create_task(flush_loop(), name="flush-loop")

    # ---- 「今天有弹幕却一条线索都没有」看门狗（2026-12-13 加）----
    #
    # 为什么要专门加一个看门狗：
    # 12-08 11:04 起，采集器里一个未定义的方法让**每一条聊天弹幕**处理时抛异常，
    # 被 except 吞掉 → 弹幕不入库 → 不建线索 → 飞书表里空空如也。
    # **日志里有 ERROR，但没人看** → 静默丢了两天半、1703 条弹幕，
    # 用户是在飞书表里发现「昨天没线索」才知道的。
    #
    # 判据不是「今天线索数为 0」（晚上不开播很正常），
    # 而是「**今天有聊天弹幕、却一条线索都没有**」。
    state._zero_lead_watchdog_task = loop.create_task(
        zero_lead_watchdog_loop(), name="zero-lead-watchdog"
    )
    log.info("零线索看门狗已启动（每 10 分钟查一次）")

    # 「弹幕在收，但一条都没进库」看门狗（2026-12-14 加）
    #
    # 为什么必须单独一个：
    # 零线索看门狗的判据是「今天聊天弹幕 ≥30 且 线索=0」，
    # **一条弹幕都没进来时它永远不会报** ——
    # 恰恰「完全没数据」是最严重的情况，却被判据挡在门外。
    # 12-14 那 6 小时的故障就是这么悄无声息地过去的。
    state._ingest_stall_task = loop.create_task(
        ingest_stall_watchdog_loop(), name="ingest-stall-watchdog"
    )
    log.info("入库停滞看门狗已启动（每 10 分钟查一次）")

    # 「触达通道卡住了」看门狗（2026-12-22 加）
    #
    # 为什么必须单独一个：采集侧的看门狗盯的是「弹幕 → 入库 → 建线索」，
    # **完全没覆盖「线索 → 触达」这一段**。
    # 12-16→12-22 那 6 天里，弹幕一直在收、线索一直在建（每天 13~67 条），
    # 所有看门狗都显示「一切正常」—— 但一条都没发出去。
    state._outreach_stall_task = loop.create_task(
        outreach_stall_watchdog_loop(), name="outreach-stall-watchdog"
    )
    log.info("触达停滞看门狗已启动（每 5 分钟查一次）")

    # 回拉飞书表里销售改过的状态（双向字段的另一条腿）
    if get_config().notify.bitable_enabled:
        state._bitable_pull_task = loop.create_task(
            bitable_pull_loop(), name="bitable-pull-loop"
        )
        log.info("飞书表状态回拉任务已启动")

        # 联系方式对账（本地有电话 → 飞书「联系方式」列空着就补上）
        state._contact_sync_task = loop.create_task(
            contact_sync_loop(), name="contact-sync-loop"
        )
        log.info("联系方式对账任务已启动")
    else:
        log.info("飞书表状态回拉任务未启动（多维表格未启用）")

    # ---- 登录态续命（2026-11-14 加）----
    #
    # 检测器判开播靠抖音 Web 端用户接口，那接口**必须登录态**；
    # 登录态过期 → 接口返回 0 字节 → 检测器全瞎 → 弹幕全丢（当天就是这么丢的）。
    # 登录态的源头是触达那个真浏览器的 profile（用户在 Edge 里用抖音，
    # sessionid 由抖音自动续期），这里定期把它读出来给检测器用。
    try:
        from src.utils.loggedin_cookie import apply_to_config, get_provider

        provider = get_provider()
        # 启动时先同步一次（检测器第一轮就能用上，不浪费一轮）
        _cookie = await asyncio.to_thread(provider.refresh, True)
        if _cookie:
            await asyncio.to_thread(apply_to_config, _cookie)
            log.info("登录态 cookie 已就绪")
        else:
            log.warning("⚠️ 没读到登录态 cookie（Edge profile 里可能没登录），"
                        "检测器可能看不见直播间")
    except Exception as e:
        log.warning(f"登录态 cookie 初始化失败: {e}")

    async def _cookie_refresh_loop():
        """定期把登录态 cookie 从源 profile 续上（后台悄悄做，不打扰用户）"""
        while True:
            try:
                await asyncio.sleep(provider.ttl_seconds)
                cookie = await asyncio.to_thread(provider.refresh, True)
                if cookie:
                    await asyncio.to_thread(apply_to_config, cookie)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"登录态续命失败: {e}")

    state._cookie_refresh_task = loop.create_task(
        _cookie_refresh_loop(), name="cookie-refresh-loop"
    )

    # 【核心修复】检测循环在独立线程中运行
    # 避免 Playwright 的 sync_playwright() 阻塞 uvicorn 事件循环导致 NiceGUI WebSocket 断连
    import threading
    import queue as _queue

    # 检测线程 → 主线程的检测结果队列
    _detection_result_queue: _queue.Queue = _queue.Queue()
    state._detection_result_queue = _detection_result_queue

    def _run_detection_thread(q: _queue.Queue):
        """独立线程：运行检测循环，结果放入队列"""
        import asyncio
        import sys
        sys.path.insert(0, str(Path(__file__).parent.resolve()))

        from src.detector.live_detector import LiveDetector
        from src.config import get_config
        from src.models.comment import MonitorAccount

        async def _worker():
            config = get_config()
            # 【核心修复】在线程内创建独立的 LiveDetector，不共享主进程的 httpx.AsyncClient
            # get_detector() 返回的是主进程单例，跨 event loop 访问会阻塞主事件循环
            detector = LiveDetector()

            async def _detect_once():
                accounts = [MonitorAccount(**acc.model_dump()) for acc in config.monitors if acc.enabled]
                if not accounts:
                    return {}
                # 【错峰修复】14账号 / 60s间隔 → 约4s/账号，平滑分散请求
                stagger_delay = config.live_detection.interval / max(len(accounts), 1)
                return await detector.batch_detect(accounts, stagger_delay=stagger_delay)

            # ---- 自检：检测器是不是「瞎了」----
            #
            # 判据（2026-11-14 实测踩过的坑）：
            #   抖音 Web 端用户接口**必须登录态**。登录态一过期，
            #   接口返回 0 字节的 body → 检测器对所有账号一律「未检测到直播」→
            #   采集器永不启动 → 一整天的弹幕全丢，而日志上一片正常。
            #
            #   所以「一个账号都没检测到」**不能**直接当成「今天没人开播」。
            #   要看「我们到底看不看得见这些账号」——
            #   info.rendered 就是这个证据（页面/接口真的把这个账号渲染出来了吗）。
            #
            # 连续 2 轮一个都看不见 → 判定检测器故障 → 立刻告警，
            # 而不是默默丢一整天。
            blind_rounds = 0
            # 接口路径连续几轮没数据（降级状态：只剩浏览器在看页面）
            api_dead_rounds = 0
            # 连续几轮「看得见在播却拿不到 room_id」（= 采集器起不来）
            roomless_rounds = 0
            # ⚠ 告警去重：盲态是**持续**状态，每 2 轮就满足一次「连续 2 轮」，
            #   不去重的话会每 4 分钟刷你一张卡（实测 15:06/15:10/15:15 连发 3 张）。
            #   同一个故障反复喊，只会让真正的新故障被淹没。
            from src.utils.notify_dedupe import NotifyDedupe

            notifier_dedupe = NotifyDedupe(cooldown_seconds=30 * 60)

            async def _check_blind(results):
                nonlocal blind_rounds, api_dead_rounds, roomless_rounds
                total = len(results)
                if not total:
                    return
                rendered = sum(1 for info in results.values() if getattr(info, "rendered", False))
                api_ok = sum(1 for info in results.values() if getattr(info, "api_ok", False))
                # 是不是撞了「验证码中间页」（= 要人工过的验证，不是登录态过期）
                verify_hits = sum(1 for info in results.values() if getattr(info, "verify_page", False))
                # 是不是被**限流降级**了（= 能自己修：重建 profile + 降频）
                degraded_hits = sum(1 for info in results.values()
                                    if getattr(info, "degraded_page", False))
                # 「看得见在播，却拿不到 room_id」—— 采集器就是靠 room_id 起连接的，
                # 拿不到 = 采集器起不来 = 弹幕一条都收不到。
                # 这是「接口活着、浏览器瞎了」那一档的信号，
                # 光看 rendered 抓不到（接口活着时 rendered 就是 True）。
                live_no_room = sum(1 for info in results.values()
                                   if getattr(info, "status", False)
                                   and not getattr(info, "room_id", ""))

                # 接口路径死了：只是降级（浏览器还在看），先记着，不群发
                # —— 因为「接口死 + 门店今天没开播」长得一样，容易误报。
                if api_ok == 0:
                    api_dead_rounds += 1
                    if api_dead_rounds == 3:
                        log.warning(f"[检测自检] 接口路径连续 3 轮没数据，"
                                    f"现在只靠浏览器判断在播（认错概率更高）")
                else:
                    if api_dead_rounds:
                        log.info(f"[检测自检] 接口路径恢复了（{api_ok}/{total}）")
                        api_dead_rounds = 0

                # 「看不见」的账号 = 降级页 + 验证页。
                # 这两种都**明确不是「没开播」**（代码里明确写了
                # 「不作为『没开播』依据」），所以这些门店的直播间
                # 检测不到在播 → 采集器不会启动 → 那些弹幕全丢。
                is_blind, blind_kind = _judge_blind(rendered, degraded_hits, verify_hits)
                invisible = degraded_hits + verify_hits

                if not is_blind:
                    if blind_rounds:
                        log.info(f"[检测自检] 恢复正常：{rendered}/{total} 个账号可见")
                        blind_rounds = 0
                        # 恢复正常 → 解除冷却：万一等下又坏了，要能立刻再报一次
                        notifier_dedupe.on_recovered()
                        await _notify_blind(recovered=True, rendered=rendered, total=total)
                    return

                blind_rounds += 1
                partial_blind = blind_kind == "partial"
                if partial_blind:
                    log.error(
                        f"[检测自检] 第 {blind_rounds} 轮：{total} 个账号里有 "
                        f"{invisible} 个看不见（{rendered} 个还能看见）"
                        f"（{blind_kind}：验证 {verify_hits} / 降级 {degraded_hits}）"
                        f"→ 这些门店的弹幕收不到"
                    )
                else:
                    log.error(f"[检测自检] 第 {blind_rounds} 轮：{total} 个账号一个都看不见"
                              f"（{blind_kind}：验证 {verify_hits} / 降级 {degraded_hits}）")
                if blind_rounds >= 2:
                    blind_rounds = 0
                    # ---- 自愈：重建检测用的 profile 副本 ----
                    #
                    # 【2026-11-15 实测】限流是按 profile 目录记的：
                    #   同一目录第 1 个账号正常渲染，第 2 个开始被降级成壳页，
                    #   等 75 秒也不恢复，**删目录重建**才恢复。
                    # 所以全盲时先把副本全删掉重建 —— 很多时候不用等人，
                    # 下一轮自己就恢复了。
                    try:
                        from src.detector.live_detector import get_detector
                        det = get_detector()
                        if getattr(det, "_seeded", None):
                            n = det._seeded.reset_all()
                            log.info(f"[检测自检] 已重建 {n} 份检测用 profile 副本"
                                     f"（限流按 profile 目录记，重建可解除）")
                    except Exception as e:
                        log.debug(f"[检测自检] 重建 profile 副本失败: {e}")
                    # 去重：同一个持续故障别反复刷屏
                    if not notifier_dedupe.should_notify("blind"):
                        log.info(f"[检测自检] 故障还在持续，"
                                 f"30 分钟内已报过，暂不重复群发")
                    else:
                        notifier_dedupe.mark_sent("blind")
                        await _notify_blind(recovered=False, rendered=rendered, total=total,
                                            verify_page=bool(verify_hits),
                                            degraded=bool(degraded_hits),
                                            partial=partial_blind, invisible=invisible)

                # ---- 第二档：看得见在播，却拿不到 room_id ----
                # 采集器靠 room_id 才能连上去；拿不到 = 弹幕一条都收不到。
                # 这种情况「账号可见」是正常的（接口活着），
                # 所以第一档（全都看不见）抓不到它，得单独盯。
                if live_no_room:
                    roomless_rounds += 1
                    log.error(f"[检测自检] 第 {roomless_rounds} 轮：{live_no_room} 个账号"
                              f"判定在播，但拿不到 room_id → 采集器起不来，弹幕收不到")
                    if roomless_rounds >= 2:
                        roomless_rounds = 0
                        # 同样是持续状态，去重（否则每 4 分钟刷一张）
                        if not notifier_dedupe.should_notify("no_room"):
                            log.info(f"[检测自检] room_id 故障还在持续，暂不重复群发")
                        else:
                            notifier_dedupe.mark_sent("no_room")
                            await _notify_blind(recovered=False, rendered=rendered, total=total,
                                                verify_page=bool(verify_hits),
                                                no_room=live_no_room)
                else:
                    if roomless_rounds:
                        log.info(f"[检测自检] room_id 恢复正常")
                        roomless_rounds = 0

            while True:
                try:
                    results = await _detect_once()
                    if results:
                        q.put(("detection_results", results))
                        await _check_blind(results)
                    config = get_config()
                    await asyncio.sleep(config.live_detection.interval)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    log.error(f"[Detection-Thread] 异常: {e}")
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        break

        asyncio.run(_worker())

    t = threading.Thread(target=_run_detection_thread, args=(_detection_result_queue,), daemon=True)
    t.start()
    state._detection_thread = t

    # 主线程监听检测结果，驱动采集
    async def _listen_detection_results():
        q = state._detection_result_queue
        while True:
            try:
                msg_type, data = q.get_nowait()
                if msg_type == "detection_results":
                        # 【诊断日志】
                    live_sids = [sid for sid, info in data.items() if info.status and info.room_id]
                    log.debug(f"[Detection-Listener] 检测结果: {len(live_sids)}个在线")

                    for sid, info in data.items():
                        if info.status and info.room_id:
                            room_id = info.room_id
                            web_rid = getattr(info, 'web_rid', '') or ''
                            if room_id not in state.collectors:
                                await start_collection(room_id, sid, info.anchor_nickname)
                            else:
                                if sid in state.monitor_states:
                                    state.monitor_states[sid]["room_id"] = room_id
                                    state.monitor_states[sid]["web_rid"] = web_rid
                                    state.monitor_states[sid]["status"] = "live"
                                    state.monitor_states[sid]["error_message"] = None
                        else:
                            # 【修复】账号不在线时也要更新状态！否则 monitor_states 保留旧状态，UI 一直显示"直播中"
                            # 但如果 collector 仍在运行（采集器证明直播间实际还在播），保留 room_id 和 live 状态
                            if sid in state.monitor_states:
                                old_room_id = state.monitor_states[sid].get("room_id", "")
                                has_collector = old_room_id and old_room_id in state.collectors
                                if has_collector:
                                    # collector 还在跑，说明直播间实际还在播，保留 room_id 和 live 状态
                                    state.monitor_states[sid]["viewer_count"] = 0
                                else:
                                    # 确实下播了，清空所有状态
                                    state.monitor_states[sid]["status"] = "idle"
                                    state.monitor_states[sid]["room_id"] = ""
                                    state.monitor_states[sid]["viewer_count"] = 0
                                    state.monitor_states[sid]["error_message"] = None
                    # 检查下播：停止没有检测到的直播间
                    for rid in list(state.collectors.keys()):
                        collector = state.collectors[rid]
                        # 如果 collector 的任务已完成（可能中途失败退出），从状态中移除
                        if collector._task is not None and collector._task.done():
                            log.warning(f"[Detection-Listener] 采集任务 {rid} 已结束但未清理，主动移除")
                            del state.collectors[rid]
                            if rid in state._collector_room_to_sec_ids:
                                for sid in state._collector_room_to_sec_ids[rid]:
                                    if sid in state.monitor_states:
                                        state.monitor_states[sid]["status"] = "idle"
                                        state.monitor_states[sid]["viewer_count"] = 0
                                        state.monitor_states[sid]["error_message"] = "采集中断"
                            del state._collector_room_to_sec_ids[rid]
                            continue
                        sids = state._collector_room_to_sec_ids.get(rid, [])
                        still_live = any(
                            data.get(sid) and data[sid].status and data[sid].room_id == rid
                            for sid in sids
                        )
                        if not still_live:
                            log.info(f"[Detection-Listener] 检测不到直播间 {rid}，停止采集")
                            await stop_collection(rid)
            except _queue.Empty:
                pass
            except Exception as e:
                log.error(f"[Detection-Listener] 异常: {e}")
            # yield 让出事件循环，让 NiceGUI 处理 WebSocket
            await asyncio.sleep(0.5)

    state._scheduler_task = loop.create_task(_listen_detection_results(), name="detection-listener")
    log.info(f"调度任务已启动（检测线程 TID={t.ident}，独立线程）✅")

    # 自动触达调度器：定时自动跑触达
    # （循环本身每 30 秒检查一次该不该跑，开关没开就什么都不做）
    from src.outreach.auto_scheduler import get_auto_scheduler
    state._outreach_auto_task = loop.create_task(
        get_auto_scheduler().loop(), name="outreach-auto-loop"
    )

    # 即时触达通道（2026-11-18 新增）
    # 新线索一落库就入队，一轮到就发 —— 不等批量轮询。
    # 和 auto_mode 独立：auto_mode 关着，这个也能开。
    from src.outreach.instant_trigger import get_instant_trigger
    await get_instant_trigger().start()
    if get_config().outreach.auto_instant:
        dry = "干跑" if get_config().outreach.auto_instant_dry_run else "真发"
        log.info(f"⚡ 新线索即时触达已开启（{dry}）")

    if get_config().outreach.auto_mode:
        mode = "干跑" if get_config().outreach.auto_dry_run else "真发"
        log.info(
            f"🤖 自动触达已开启：每 {get_config().outreach.auto_interval_minutes} 分钟一轮，"
            f"模式 {mode}"
        )


async def on_shutdown():
    """NiceGUI 关闭前回调 — 清理资源"""
    log.info("正在关闭...")

    # 停止调度任务
    if state._scheduler_task and not state._scheduler_task.done():
        state._scheduler_task.cancel()
        try:
            await state._scheduler_task
        except asyncio.CancelledError:
            pass

    if state._flush_task and not state._flush_task.done():
        state._flush_task.cancel()

    if state._bitable_pull_task and not state._bitable_pull_task.done():
        state._bitable_pull_task.cancel()

    # 联系方式对账
    if state._contact_sync_task and not state._contact_sync_task.done():
        state._contact_sync_task.cancel()
        try:
            await state._contact_sync_task
        except asyncio.CancelledError:
            pass

    if state._outreach_auto_task and not state._outreach_auto_task.done():
        state._outreach_auto_task.cancel()
        try:
            await state._outreach_auto_task
        except asyncio.CancelledError:
            pass

    # 零线索看门狗
    if state._zero_lead_watchdog_task and not state._zero_lead_watchdog_task.done():
        state._zero_lead_watchdog_task.cancel()
        try:
            await state._zero_lead_watchdog_task
        except asyncio.CancelledError:
            pass

    # 入库停滞看门狗
    if state._ingest_stall_task and not state._ingest_stall_task.done():
        state._ingest_stall_task.cancel()
        try:
            await state._ingest_stall_task
        except asyncio.CancelledError:
            pass

    # 即时触达通道
    try:
        from src.outreach.instant_trigger import get_instant_trigger
        await get_instant_trigger().stop()
    except Exception as e:
        log.warning(f"停即时触达通道失败: {e}")

    # 停止检测线程（daemon 线程，主进程退出时自动终止）
    if hasattr(state, '_detection_thread') and state._detection_thread:
        log.info("检测线程已关闭")

    # 断开所有采集器
    for room_id in list(state.collectors.keys()):
        await stop_collection(room_id)

    # 刷写剩余数据
    if state.db:
        await state.db.flush_buffer()

    # 关闭 TaskManager
    await close_task_manager()

    # 停止实时线索服务
    if state.lead_service:
        await state.lead_service.stop()
        log.info(f"📊 实时筛查统计: {state.lead_service.stats}")

    # 关闭资源
    await close_database()
    await close_detector()

    # 关闭签名服务
    from src.utils.signer_manager import get_signer_manager
    signer_manager = get_signer_manager()
    await signer_manager.stop()

    log.info("已安全关闭 👋")


if __name__ == "__main__":
    main()
