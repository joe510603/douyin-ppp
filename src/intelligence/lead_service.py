"""实时线索服务 — 弹幕进来即判定，异步落库 + 推送飞书

设计要点：
1. **打分在热路径但极轻**：纯正则，几十微秒，不拖慢采集
2. **落库与推送在旁路队列**：asyncio.Queue 缓冲，后台 worker 处理，
   飞书超时不会阻塞弹幕采集
3. **推送去重**：同一用户 N 分钟内不重复推（避免刷屏）
4. **证据累积**：同一用户多次发言，证据弹幕会累加，意向等级取最高

不依赖 LLM —— 这是主力路径。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Optional

from ..config import get_config
from ..models.comment import LiveComment
from ..models.lead import Lead, IntentLevel, INTENT_LEVEL_ORDER, fmt_dt
from ..storage.db_storage import get_db
from ..utils.logger import get_logger
from .contact_extractor import extract_contacts
from .intent_analyzer import _build_self_names
from .rule_scorer import RuleScorer, ScoreResult
from ..storage.db_storage import close_cursor

log = get_logger("lead_service")

# 队列最大长度，超了丢弃最旧的（背压保护）
_MAX_QUEUE = 2000

# 平台占位用户 id：弹幕流里会出现 user_id='111111' / '0' 的系统消息，
# 它们不是真人。历史扫描路径（query_user_activity）本来就排除了这两个，
# 实时路径必须对齐，否则占位账号会混进线索池。
_PLACEHOLDER_USER_IDS = {"111111", "0"}


class LeadService:
    """实时购车意向线索服务"""

    def __init__(self):
        self.config = get_config()
        self.scorer = RuleScorer(min_level=self.config.lead.min_intent_level)
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=_MAX_QUEUE)
        self._worker: Optional[asyncio.Task] = None
        self._self_names = _build_self_names(self.config)
        # 自家账号的 secUid 集合（2026-11-17 加）
        # —— 用来认出「这条弹幕是主播自己发的」，排除在线索池外。
        self._own_sec_ids: set[str] = set()
        for m in getattr(self.config, "monitors", []) or []:
            sec = (getattr(m, "sec_user_id", "") or "").strip()
            if sec:
                self._own_sec_ids.add(sec)
        # 自家账号的 display_id（抖音号/displayId）—— secUid 拿不到时的兜底。
        # MonitorItem 里没有 display_id 字段（只有 name/sec_user_id），
        # 所以这个集合只能靠「自家账号发过的弹幕」反推 —— 而这需要查库，
        # 不能在 __init__ 里做（会拖慢启动）。留空即可，
        # 真正的兜底是 secUid 比对（proto field 46，正常弹幕都有）。
        self._own_display_ids: set[str] = set()
        # 最近推送过的用户 → 上次推送时间（去重冷却）
        self._pushed_at: dict[str, datetime] = {}
        # 最近写入多维表格的用户 → 上次写入时间（写表冷却）
        self._bitable_at: dict[str, datetime] = {}
        # 运行期统计
        self.stats = {
            "scanned": 0,
            "hits": 0,
            "excluded": 0,
            "pushed": 0,
            "tabled": 0,
            "dropped": 0,
        }

    # ============================================================
    # 生命周期
    # ============================================================

    async def start(self):
        """启动后台 worker"""
        if self._worker and not self._worker.done():
            return
        self._worker = asyncio.create_task(self._worker_loop(), name="lead-service")
        log.info(f"实时线索服务已启动（最低等级 {self.config.lead.min_intent_level}）")

    async def stop(self):
        """停止 worker（会先把队列排空）"""
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    async def _worker_loop(self):
        """后台消费队列"""
        while True:
            try:
                item = await self._queue.get()
            except asyncio.CancelledError:
                break
            if item is None:
                break
            try:
                await self._handle(item)
            except Exception as e:
                log.opt(exception=True).error(f"实时线索处理失败: {e}")
            finally:
                self._queue.task_done()

    # ============================================================
    # 热路径：打分 + 入队（非阻塞）
    # ============================================================

    def _is_own_account(self, comment: LiveComment) -> bool:
        """这条弹幕是不是「自家/主播账号自己发的」？

        2026-11-17 实测踩到的坑：门店官方号自己在直播间发的口播文案
        （「SU7-YU7-澎程，首付、分期…点击右下角私信主播领取！！」）
        被规则打分器判成「价格询问、金融补贴」→ 当成高意向客户入池 →
        程序**给人家发了留言广告**。等于对着自己人/同行打广告。

        判据（按可靠度）：
        1. **secUid** —— 永久不变、唯一，最可靠。弹幕发送者的 secUid
           等于主播的 secUid（= anchor_id）→ 就是主播自己发的。
        2. **anchor_id 直接比对** —— 采集器拿到的 anchor_id 就是主播 sec_uid，
           跟发送者 secUid 一样。这是同一件事的两种说法，
           保留是为了在 secUid 缺失时兜底。

        ⚠ 不用昵称比对：配置里的名字带「认证徽章」后缀
        （「小米汽车-成都金牛凯德体验店 认证徽章」），
        弹幕里的昵称没有（「小米汽车-成都金牛凯德体验店」），
        归一化后对不上 → 排除失效（这就是这个 bug 的根因）。
        """
        sender_sec = (getattr(comment, "user_sec_id", "") or "").strip()
        anchor_sec = (getattr(comment, "anchor_id", "") or "").strip()

        # 主播自己发的
        if sender_sec and anchor_sec and sender_sec == anchor_sec:
            return True
        # 我们监控的账号（可能是连麦/多主播）
        if sender_sec and sender_sec in self._own_sec_ids:
            return True
        # 兜底：抖音号（display_id）跟自家账号的 display_id 一样
        # （secUid 拿不到时的最后一道防线）
        if not sender_sec:
            sender_did = (getattr(comment, "user_display_id", "") or "").strip()
            if sender_did and sender_did in self._own_display_ids:
                return True
        return False

    def submit(self, comment: LiveComment) -> Optional[ScoreResult]:
        """
        对一条新弹幕打分，命中则入队等待落库。

        这个函数在采集热路径上被调用，必须**极轻且不阻塞**。

        Returns:
            命中的打分结果；未命中返回 None
        """
        if not self.config.lead.realtime_enabled:
            return None
        if comment.message_type != "WebcastChatMessage":
            return None
        # 平台占位用户不是真人
        if str(comment.user_id or "") in _PLACEHOLDER_USER_IDS:
            return None
        # 【2026-11-17 关键修复】主播/自家账号自己发的弹幕**不是线索**
        #
        # 实测踩到的坑：门店官方号「小米汽车-成都金牛凯德体验店」自己在直播间
        # 发的口播文案「SU7-YU7-澎程，首付、分期、全款、补贴各种方案，
        # 点击右下角私信主播领取！！」被规则打分器判成「价格询问、金融补贴」，
        # 于是当成一条高意向客户线索入池，程序还**给人家发了留言广告** ——
        # 等于对着自己人/同行的号发广告。
        #
        # 判据用 **secUid**（永久不变、唯一），不用昵称：
        # 昵称会带「认证徽章」这类后缀（配置里叫「…体验店 认证徽章」，
        # 弹幕里叫「…体验店」），归一化后对不上 → 排除失效。
        if self._is_own_account(comment):
            self.stats["excluded"] += 1
            return None

        try:
            result = self.scorer.score(
                comment.content, comment.user_nickname, self._self_names
            )
        except Exception as e:
            log.warning(f"规则打分异常: {e}")
            return None

        self.stats["scanned"] += 1
        if result.excluded:
            self.stats["excluded"] += 1
            return None
        if not result.is_lead:
            return None

        self.stats["hits"] += 1
        try:
            self._queue.put_nowait((comment, result))
        except asyncio.QueueFull:
            self.stats["dropped"] += 1
            return None
        return result

    # ============================================================
    # 旁路：落库 + 推送
    # ============================================================

    @staticmethod
    def build_lead(
        comment: LiveComment,
        result: ScoreResult,
        contact=None,
    ) -> Optional[Lead]:
        """把一条命中弹幕组装成 Lead（**不落库**）

        回捞脚本（scripts/backfill_dropped_leads.py）复用这一套装配逻辑，
        免得「实时入库」和「回捞」两套口径各写一遍、越走越偏。

        Args:
            comment: 原始弹幕
            result: 打分结果
            contact: 已提取的联系方式（不给就自己提一次）

        Returns:
            Lead；lead_key 取不到时返回 None
        """
        if contact is None:
            contact = extract_contacts([comment.content])

        lead_key = comment.user_display_id or comment.user_id or (
            f"{comment.room_id}:{comment.user_nickname}"
        )
        if not lead_key:
            return None

        return Lead(
            lead_key=lead_key,
            user_id=comment.user_id or "",
            display_id=comment.user_display_id or "",
            nickname=comment.user_nickname or "",
            # 弹幕里就带着这个人的 secUid —— 直接存下来，
            # 触达时就能跳过搜索（搜索要 20 秒且最容易被限流）
            sec_uid=(getattr(comment, "user_sec_id", "") or "").strip(),
            room_id=comment.room_id or "",
            monitor_name=comment.monitor_name or "",
            intent_level=result.level,
            intent_score=result.score,
            intent_reason=result.reason,
            car_model=result.car_model,
            contact_type=contact.contact_type,
            contact_value=contact.value,
            evidence=json.dumps([comment.content[:200]], ensure_ascii=False),
            evidence_count=1,
            comment_count=1,
            # 最后一次抓到的时间 = 这条弹幕的时间
            # （触达排序按它倒序：「最近抓到的线索先留言」）
            last_hit_at=fmt_dt(comment.create_time),
            source="rule",
        )

    async def _handle(self, item: tuple[LiveComment, ScoreResult]):
        """处理一条命中线索：落库 + 按条件推飞书"""
        comment, result = item
        db = get_db()
        if not db or not db._db:
            return

        contact = extract_contacts([comment.content])

        lead = self.build_lead(comment, result, contact)
        if lead is None:
            return
        lead_key = lead.lead_key

        try:
            lead_id = await db.upsert_lead(lead)
        except Exception as e:
            log.error(f"线索落库失败 {lead_key}: {e}")
            return

        # 取回已存的 record_id 和同步状态标记，避免每次写表都全表扫描一遍。
        # bitable_synced_status 必须取回真实值——它是判断
        # 「本地状态是否真的变了」的唯一依据，
        # 用默认值会误判成「本地没改过」而漏写状态。
        if lead_id:
            lead.id = lead_id
            try:
                row = await db.get_lead(lead_id)
                if row:
                    lead.bitable_record_id = row.get("bitable_record_id") or ""
                    lead.bitable_synced_status = row.get("bitable_synced_status") or ""
            except Exception:
                pass

        # ---- 写入多维表格（与群推送解耦：群推送关掉也不影响上表）----
        await self._maybe_sync_bitable(db, lead, result.level)

        # ---- 新线索即时触达（2026-11-18 新增）----
        #
        # 放在**落库之后**：只有真正存进线索池了才算「新进线索」。
        # 通知是**非阻塞**的 —— 触达通道慢或者坏了，都不能拖住实时采集链路。
        #
        # 只通知**这一条**，触达通道会按抖音号只处理它，
        # 积压的旧线索一条都不会被卷进来。
        try:
            from ..outreach.instant_trigger import notify_new_lead

            notify_new_lead({
                "lead_id": lead_id,
                "display_id": lead.display_id or "",
                "nickname": lead.nickname or "",
                "intent_level": lead.intent_level,
                "intent_score": lead.intent_score,
            })
        except Exception as e:
            # 通知失败**绝不能**影响线索落库 —— 这里只记日志
            log.warning(f"即时触达通知失败（不影响线索落库）: {e}")

        # ---- 新电话 → 飞书告警（用户 2026-12-13 要求）----
        #
        # 客户主动留电话是最值钱的线索：销售能**马上打过去**，
        # 不用等系统慢慢触达、也不用等他自己回私信。
        #
        # 只在「这个号码**第一次**出现」时报 ——
        # 同一个人后面又说一遍号码、老线索补上号码，都不用再报（否则会刷屏）。
        try:
            await self._maybe_notify_new_phone(db, lead, contact, comment)
        except Exception as e:
            log.warning(f"新电话通知失败（不影响线索落库）: {e}")

        # 是否需要推飞书
        if not self.config.lead.realtime_push:
            return
        push_levels = self.config.notify.push_levels or ["high", "medium"]
        if result.level not in push_levels:
            return
        if self.config.notify.contact_only and not contact.has_contact:
            return
        if self._in_cooldown(lead_key):
            return

        await self._push(lead, db)

    async def _maybe_notify_new_phone(self, db, lead: Lead, contact, comment) -> None:
        """客户在弹幕里留了电话 → 飞书告警群 @ 一下

        「新」的判据：**这个号码在库里是第一次出现**。
        同一个人重复说、老线索后来才补上号码 → 不报（避免刷屏）。

        通知失败只记日志，**绝不能**影响线索落库/触达。
        """
        if not getattr(self.config.notify, "alert_new_phone", True):
            return
        phone = getattr(contact, "phone", "") or ""
        if not phone:
            return

        # 这个号码以前有没有出现过？（排除当前这条自己）
        try:
            cur = await db._db.execute(
                "SELECT COUNT(*) FROM leads WHERE contact_value LIKE ? AND id != ?",
                [f"%{phone}%", lead.id or -1],
            )
            row = await cur.fetchone()
            await close_cursor(cur)
            existed = int(row[0]) if row else 0
        except Exception as e:
            log.warning(f"查号码是否已出现过失败: {e}")
            return
        if existed > 0:
            return

        from ..notify.alerts import notify_new_phone

        ok, err = await notify_new_phone(
            phone=phone,
            nickname=lead.nickname or "",
            display_id=lead.display_id or "",
            intent_level=lead.intent_level or "",
            source=f"弹幕（{lead.monitor_name or '未知直播间'}）",
            comment=(getattr(comment, "content", "") or "")[:80],
        )
        if ok:
            log.info(f"📞 新电话已通知：{phone}（{lead.nickname or '匿名'}）")
        else:
            log.warning(f"新电话通知没发出去: {err}")

    async def _push(self, lead: Lead, db):
        """推送到飞书群"""
        from ..notify.feishu import get_notifier

        notifier = get_notifier(self.config)
        if not notifier.is_configured:
            return

        ok, err = await notifier.push_leads(
            [{
                "nickname": lead.nickname,
                "display_id": lead.display_id,
                "intent_level": lead.intent_level,
                "intent_score": lead.intent_score,
                "intent_reason": lead.intent_reason,
                "car_model": lead.car_model,
                "contact_value": lead.contact_value,
                "monitor_name": lead.monitor_name,
                "live_room": lead.live_room,
            }],
            title="🔔 新购车意向",
        )

        if ok:
            self.stats["pushed"] += 1
            self._pushed_at[lead.lead_key] = datetime.now()
            if self.config.notify.mark_pushed:
                try:
                    await db.mark_leads_pushed([lead.id] if lead.id else [])
                except Exception:
                    pass
            log.info(
                f"[实时线索] 已推送飞书: {lead.nickname} "
                f"({lead.intent_level} {lead.intent_score}分) {lead.intent_reason}"
            )
        else:
            log.warning(f"[实时线索] 飞书推送失败: {err}")

    def _in_cooldown(self, lead_key: str) -> bool:
        """同一用户是否处于推送冷却期"""
        cooldown = self.config.lead.push_cooldown_minutes
        if cooldown <= 0:
            return False
        last = self._pushed_at.get(lead_key)
        if last and datetime.now() - last < timedelta(minutes=cooldown):
            return True
        return False

    def _in_bitable_cooldown(self, lead_key: str) -> bool:
        """同一用户距离上次写表的间隔"""
        cooldown = self.config.notify.bitable_cooldown_minutes
        if cooldown <= 0:
            return False
        last = self._bitable_at.get(lead_key)
        if last and datetime.now() - last < timedelta(minutes=cooldown):
            return True
        return False

    async def _maybe_sync_bitable(self, db, lead: Lead, level: str):
        """把线索写入飞书多维表格

        **与群推送解耦**：群机器人关掉（webhook 没配）时，上表照常进行——
        线索表才是长期沉淀的地方，群推送只是即时提醒。

        同一用户短时间内重复命中只更新不新建，避免把表刷爆。
        """
        cfg = self.config.notify
        if not cfg.bitable_enabled:
            return

        levels = cfg.bitable_levels or ["high", "medium", "low"]
        if level not in levels:
            return
        if self._in_bitable_cooldown(lead.lead_key):
            return

        result = await sync_leads_to_bitable([lead], db=db, config=self.config)
        self._bitable_at[lead.lead_key] = datetime.now()
        if not result.get("error"):
            self.stats["tabled"] = self.stats.get("tabled", 0) + 1


async def sync_leads_to_bitable(
    leads: list[Lead],
    db=None,
    config=None,
) -> dict:
    """把一批线索写入飞书多维表格（按抖音号去重，命中已有则更新）

    实时筛查和历史回扫共用这条路径。
    """
    from ..notify.bitable import get_bitable_writer

    if config is None:
        from ..config import get_config
        config = get_config()

    if not config.notify.bitable_enabled:
        return {"created": 0, "updated": 0, "failed": 0, "error": "", "record_ids": {}}
    if not leads:
        return {"created": 0, "updated": 0, "failed": 0, "error": "", "record_ids": {}}

    writer = get_bitable_writer(config)
    if not writer.is_configured:
        log.warning("[多维表格] 未配置完整或找不到 lark-cli，跳过写入")
        return {"created": 0, "updated": 0, "failed": 0, "error": "未配置", "record_ids": {}}

    now = datetime.now()
    payloads = []

    # 统一从 DB 回填真实状态（record_id + 上次同步标记）。
    # 调用方构造的 Lead 对象里这两个字段可能还是默认值，
    # 而它们正是判断「本地状态是否真的变了」的唯一依据。
    db_rows: dict[str, dict] = {}
    if db is not None:
        keys = [lead.lead_key for lead in leads if lead.lead_key]
        if keys:
            try:
                rows = await db.get_leads_by_keys(keys)
                db_rows = {r.get("lead_key") or "": r for r in rows}
            except Exception:
                db_rows = {}

    for lead in leads:
        row = db_rows.get(lead.lead_key) or {}
        synced_status = (
            row.get("bitable_synced_status")
            or getattr(lead, "bitable_synced_status", "")
            or ""
        )
        record_id = (
            row.get("bitable_record_id")
            or getattr(lead, "bitable_record_id", "")
            or ""
        )
        # 状态也以 DB 为准（DB 才是运营改状态的落点）
        status = row.get("status") or lead.status
        outreach_status = row.get("outreach_status") or lead.outreach_status

        payloads.append({
            "lead_key": lead.lead_key,
            "display_id": lead.display_id,
            "nickname": lead.nickname,
            "intent_level": lead.intent_level,
            "intent_score": lead.intent_score,
            "intent_reason": lead.intent_reason,
            "car_model": lead.car_model,
            "contact_value": lead.contact_value,
            "monitor_name": lead.monitor_name,
            "live_room": lead.live_room,
            "evidence": lead.evidence,
            "status": status,
            "outreach_status": outreach_status,
            # 上次同步进飞书时的状态，用来判断本地状态是否真的变了。
            # 销售在飞书表里改过的状态是权威值，不能被本地默认值覆盖回去。
            "bitable_synced_status": synced_status,
            "_bitable_record_id": record_id,
            "_found_ts": int(now.timestamp() * 1000),        # http 后端用毫秒时间戳
            "_found_at": now.strftime("%Y-%m-%d %H:%M:%S"),  # lark_cli 后端用字符串
        })

    try:
        result = await writer.sync_leads(payloads)
    except Exception as e:
        log.error(f"[多维表格] 写入失败: {e}")
        return {"created": 0, "updated": 0, "failed": len(payloads), "error": str(e), "record_ids": {}}

    if result.get("error"):
        log.error(f"[多维表格] 写入失败: {result['error']}")
        return result

    # 回写 record_id + 同步状态标记
    record_ids = result.get("record_ids") or {}
    if db is not None and record_ids:
        from ..notify.bitable import build_synced_status, status_changed

        # 按 lead_key 找 payload——payload 里才是回填后的真实状态
        payload_by_key = {p.get("lead_key"): p for p in payloads}
        lead_by_key = {lead.lead_key: lead for lead in leads}

        for key, rid in record_ids.items():
            lead = lead_by_key.get(key)
            payload = payload_by_key.get(key)
            if not rid or not lead or not lead.id or not payload:
                continue
            updates: dict = {"bitable_record_id": rid}
            # 只有状态真被写进飞书了，才更新同步标记。
            # 被守卫跳过时标记保持原样，下次同步仍会认为「本地没改过」，
            # 于是继续保留销售在飞书表里改过的值。
            if status_changed(payload):
                updates["bitable_synced_status"] = build_synced_status(payload)
            try:
                await db.update_lead(lead.id, **updates)
            except Exception:
                pass

    log.info(
        f"[多维表格] {result.get('created', 0)} 新建 / {result.get('updated', 0)} 更新 "
        f"— {len(payloads)} 条线索"
    )
    return result


# ============================================================
# 反向同步：把飞书表里销售改过的状态拉回本地
# ============================================================

# 飞书表里的状态文案 → 本地 status / outreach_status
_FEISHU_STATUS_TO_LOCAL = {
    "待处理": "new",
    "已跟进": "contacted",
    "已忽略": "ignored",
    # 销售拿到电话/微信了 → 终态，别再留言
    "已留资": "converted",
}
_FEISHU_OUTREACH_TO_LOCAL = {
    "待触达": "pending",
    "搜索中": "searching",
    "已定位": "found",
    "已留言": "commented",
    "失败": "failed",
    "已跳过": "skipped",
    # 「这次没搜到」不是终态，等下轮重试
    "搜不到": "not_found",
    # 「已留资」→ 终态，不再进触达队列
    "已留资": "converted",
    # 「已私信」= 私信兜底（没作品 → 改发私信），终态
    "已私信": "messaged",
}


def _本地状态比快照新(outreach_at: str | None, snapshot_at: datetime) -> bool:
    """本地状态是不是在这一轮回拉开始**之后**才改的？

    是 → 飞书那边读到的是**旧快照**，拿它覆盖会吃掉刚做的修改
    （2026-11-26 实测：批量修复后，正在处理中的 3 条被盖回「已跳过」）。

    ``outreach_at`` 是「状态最后一次被写的时间」（worker 改状态时写），
    比 ``updated_at`` 可靠 —— ``updated_at`` 只在线索内容变化时才动。
    """
    raw = str(outreach_at or "").strip()
    if not raw:
        return False
    try:
        ts = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return False
    # 按秒比（SQLite 的 datetime('now','localtime') 只到秒，
    # 快照时间带微秒）—— 同一秒内改的也算「比快照新」，宁可跳过一轮，
    # 也不能用旧快照把刚做的修改吃掉。
    return ts >= snapshot_at.replace(microsecond=0)


async def pull_bitable_status(db=None, config=None) -> dict:
    """把飞书表里销售手动改过的状态回流到本地

    「处理状态」「触达状态」是双向字段：销售在飞书表里改，本地网页也能改。
    本程序只负责往飞书写线索，**不能**把销售改过的值覆盖回去——
    但本地的线索中心也应该反映销售的处理进度，所以要定期拉回来。

    只在「本地状态相对上次同步没变过」时才采纳飞书的值，
    避免本地运营刚改完就被飞书端的旧值冲掉。

    Returns:
        {"pulled": n, "updated": n, "skipped": n, "error": str}
    """
    result = {"pulled": 0, "updated": 0, "skipped": 0, "error": ""}

    # ⚠️ 本轮回拉的「飞书快照时间」（2026-11-26 加）
    #
    # 为什么需要：回拉先 fetch_status_map() 拿到飞书的**快照**，
    # 再逐条跟本地比对。这中间本地可能刚被改过（触达在跑、
    # 或者刚做完一次批量修复）—— 那时飞书快照已经是**旧值**，
    # 拿它去覆盖，就会把刚刚的修改吃掉。
    #
    # 实测（2026-11-26）：批量修复 323 条线索后，
    # 正在处理中的 3 条被回拉用旧快照盖回「已跳过」。
    #
    # 所以：**本地状态在这一轮开始之后才改过的，一律不采纳飞书的值**
    #（本地的更新，比飞书的快照新）。
    snapshot_at = datetime.now()

    if config is None:
        config = get_config()
    if db is None:
        db = get_db()
    if not db or not getattr(db, "_db", None):
        result["error"] = "数据库未就绪"
        return result
    if not config.notify.bitable_enabled:
        result["error"] = "未启用多维表格"
        return result

    from ..notify.bitable import get_bitable_writer

    writer = get_bitable_writer(config)
    if not writer.is_configured:
        result["error"] = "未配置"
        return result

    try:
        status_map = await writer.fetch_status_map()
    except Exception as e:
        result["error"] = str(e)
        return result

    if not status_map:
        result["error"] = "读到 0 条记录"
        return result

    result["pulled"] = len(status_map)

    # 取本地有 record_id 的线索（只有这些才对得上飞书的记录）
    cursor = await db._db.execute(
        "SELECT id, display_id, status, outreach_status, bitable_synced_status, "
        "outreach_at, bitable_record_id FROM leads WHERE display_id != ''"
    )
    rows = await cursor.fetchall()
    await close_cursor(cursor)

    from ..notify.bitable import STATUS_LABELS, OUTREACH_LABELS

    updated = 0
    skipped = 0
    for row in rows:
        r = dict(row)
        remote = status_map.get(r.get("display_id") or "")
        if not remote:
            continue

        remote_st = remote.get("处理状态") or ""
        remote_os = remote.get("触达状态") or ""

        local_st = STATUS_LABELS.get(r.get("status") or "", "待处理")
        local_os = OUTREACH_LABELS.get(r.get("outreach_status") or "", "待触达")

        # 飞书端状态为空 → 说明这条记录建的时候状态字段被跳过了
        # （历史记录，或首次同步时守卫判定「本地没变过」而没写）。
        # 把本地的值补写回飞书，否则飞书表里这一格永远是空白，
        # 销售看着会以为这条线索还没被处理。
        # 只补空字段，不覆盖飞书端已有的值——销售改过的状态依然是权威的。
        if not remote_st or not remote_os:
            if await _write_back_status(writer, r, local_st, local_os, remote_st, remote_os):
                updated += 1
            continue

        # 本地状态和上次同步进飞书的值一致 → 说明本地这次没动过，
        # 可以安全采纳飞书的值（销售改的）
        synced = (r.get("bitable_synced_status") or "").strip()
        if synced:
            s_st, _, s_os = synced.partition("|")
            local_unchanged = (local_st == (s_st or "").strip())
            local_unchanged = local_unchanged and (local_os == (s_os or "").strip())
        else:
            # 从没同步过 → 本地状态是默认的，采纳飞书的
            local_unchanged = local_st == "待处理" and local_os == "待触达"

        # ⚠️ 本地在这一轮回拉**开始之后**才改过状态 → 飞书快照是旧的，
        #   拿它覆盖会把刚刚的修改吃掉（2026-11-26 实测：修好的线索被盖回）。
        #   本地更新 → 本地说了算，这一轮不管它。
        if _本地状态比快照新(r.get("outreach_at"), snapshot_at):
            skipped += 1
            continue

        if not local_unchanged:
            skipped += 1
            continue

        updates: dict = {}
        new_status = _FEISHU_STATUS_TO_LOCAL.get(remote_st)
        if new_status and new_status != r.get("status"):
            updates["status"] = new_status
        new_outreach = _FEISHU_OUTREACH_TO_LOCAL.get(remote_os)
        if new_outreach and new_outreach != r.get("outreach_status"):
            updates["outreach_status"] = new_outreach

        # 人工把线索放回队列（飞书里把「触达状态」改成「待触达」）
        # → 给它一次全新机会，把「搜不到」累计次数清零。
        # 不清零的话，它下一轮又搜不到就立刻又被跳过 —— 人工的放回等于白放。
        if updates.get("outreach_status") == "pending":
            updates["not_found_count"] = 0

        # ---- 「已留资」两列必须一起生效 ----
        #
        # 销售在飞书表里把状态改成「已留资」（意思是已经拿到电话/微信了），
        # 不管改的是「处理状态」还是「触达状态」那一列，
        # 这个人就**不该再被留言**了 → 触达状态必须一起变成终态。
        #
        # 反过来也成立：只把处理状态改成「已留资」而触达状态还写着「待触达」，
        # 这个人照样会被系统翻出来留言 —— 那是骚扰。
        if new_status == "converted" or new_outreach == "converted":
            updates["status"] = "converted"
            updates["outreach_status"] = "converted"

        if not updates:
            skipped += 1
            continue

        # 同步标记也跟着更新成飞书端的值，避免下一轮又认为「本地没改过」
        updates["bitable_synced_status"] = f"{remote_st or local_st}|{remote_os or local_os}"
        try:
            await db.update_lead(r["id"], **updates)
            updated += 1
            # 「已留资」要把**两列**都写回飞书，
            # 否则两列各说各话：本地是「已留资」、飞书还写着「待触达」，
            # 下一轮回拉又会把本地的终态改回「待触达」。
            if updates.get("outreach_status") == "converted":
                try:
                    await writer.patch_fields(
                        r.get("bitable_record_id") or "",
                        {"处理状态": "已留资", "触达状态": "已留资"},
                    )
                except Exception as e:
                    log.warning(f"[多维表格] 写回「已留资」失败: {e}")
        except Exception:
            pass

    result["updated"] = updated
    result["skipped"] = skipped
    if updated:
        log.info(f"[多维表格] 回拉状态：{updated} 条已更新，{skipped} 条跳过")
    return result


async def _write_back_status(
    writer, row: dict, local_st: str, local_os: str, remote_st: str, remote_os: str
) -> bool:
    """把本地的状态补写回飞书（飞书端该字段为空时）

    只补空字段，不覆盖飞书端已有的值——
    销售改过的状态依然是权威的。
    """
    rid = row.get("bitable_record_id") or ""
    if not rid:
        return False
    patch: dict = {}
    if not remote_st:
        patch["处理状态"] = local_st
    if not remote_os:
        patch["触达状态"] = local_os
    if not patch:
        return False
    try:
        await writer.patch_fields(rid, patch)
        return True
    except Exception as e:
        log.warning(f"[多维表格] 补写状态失败 {rid}: {e}")
        return False


_service: Optional[LeadService] = None


def get_lead_service() -> LeadService:
    """获取全局线索服务"""
    global _service
    if _service is None:
        _service = LeadService()
    return _service
