"""
抖音直播弹幕 WebSocket 接收服务

架构：
  主播本地 Windows PC
    └─ DouyinBarrageGrab（基于系统代理抓包）
         └─ WebSocket 推送到 ws://<你的服务器IP>:8888
              ↓ 本服务接收
  AI 卖货机器人 (Linux Docker)
    └─ 解析弹幕 → 按 room_id 找对应 device → 串行化进 LLM
         └─ 走 xiaozhi_pipeline.py → TTS → 设备扬声器播出
              └─ 同时落 LiveDialogSession/Message

启动方式（独立于 FastAPI 主服务，用 uvicorn 起在 8888 端口）：
    python -m uvicorn app.services.barrage_listener:app --host 0.0.0.0 --port 8888
    或在 Docker 容器里用 supervisord 同时拉起 8000/8888 两个进程

DouyinBarrageGrab 推过来的消息格式（参考其 README + BarrageMessages.cs）：
  - text 格式：{"type":"ChatMessage","data":{"roomId":"...","content":"...","nickname":"...","userId":"..."}}
  - 礼物/点赞等不在我们处理范围，忽略
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from sqlalchemy.orm import Session

from app.db import SessionLocal, engine, Base
from app.models import (
    Device, LiveDialogSession, LiveDialogMessage, AuditLog, Customer,
    CustomerBlacklist, SpeechConfig,
)
from app.services import llm as llm_svc
from app.config import settings

_log = logging.getLogger("barrage.listener")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")


# ============================================================
# 黑名单匹配（功能⑧，2026-09-01）
# ============================================================

def is_blacklisted(db, customer_id: int, user_nick: str, user_id: str = "") -> bool:
    """黑名单匹配：条目有 user_id 且弹幕带 user_id → 精确匹配 user_id；否则昵称精确匹配。

    返回 True 表示该用户的互动应被静默丢弃。
    """
    if not customer_id:
        return False
    if not (user_nick or user_id):
        return False
    rows = (
        db.query(CustomerBlacklist)
        .filter_by(customer_id=customer_id)
        .all()
    )
    for b in rows:
        if b.user_id and user_id and b.user_id == user_id:
            return True
        if b.user_nick and user_nick and b.user_nick == user_nick:
            return True
    return False


# ============================================================
# av96-3：商家/运营刷屏过滤（2026-09-11）
# ============================================================
# 背景（av95 审计）：2026-09-10 全天 572 条弹幕里，账号「刷刷好物」一人发了 141 条
# （占全场最多），内容是反复刷自己的规格（"多功能强力胶，拍一发三""一支20g，三支到手60g"）。
# AI 把每一条都当观众提问去回答，形成 273 条无意义往返，观众看不下去直接问
# 「主播，你这是在播放录屏吗？」—— 既烧 LLM 费用又严重损伤观感。
#
# 决策（用户 2026-09-11 拍板）：**过滤，不触发 AI 应答**，双重判定：
#   ① 昵称名单：客户在「直播话术配置」里维护的商家/运营账号昵称（精确匹配）
#   ② 高频重复：同一昵称在 _FLOOD_WINDOW_SEC 秒内发言 ≥ _FLOOD_MAX_MSGS 条
# 命中后弹幕**照常落库展示**（列表能看到，标注原因），只是不调 LLM、不扣费。
_FLOOD_WINDOW_SEC = 60.0     # 滑动窗口长度（秒）
_FLOOD_MAX_MSGS = 8          # 窗口内同一昵称发言达到该条数 → 判定刷屏

# 内存：mac -> {nick -> [ts, ts, ...]}（只保留窗口内的）
_flood_history: dict[str, dict[str, list[float]]] = {}
# 内存：customer_id -> set(nick)（商家名单缓存，避免每条弹幕都查库）
_flood_name_cache: dict[int, tuple[set[str], float]] = {}
_FLOOD_NAME_TTL = 60.0


def _is_flooding(mac: str, user_nick: str, now: float | None = None) -> tuple[bool, int]:
    """高频判定：同一设备+昵称在 60s 滑动窗口内发言是否 ≥ _FLOOD_MAX_MSGS。

    返回 (是否刷屏, 窗口内条数)。纯内存、纯计数，便于单测。
    空昵称不参与判定（匿名声明的消息量不足以证明刷屏，宁可放行）。
    """
    if not mac or not user_nick:
        return False, 0
    now = time.time() if now is None else now
    bucketed = _flood_history.setdefault(mac, {})
    q = bucketed.setdefault(user_nick, [])
    q.append(now)
    cutoff = now - _FLOOD_WINDOW_SEC
    while q and q[0] < cutoff:      # 弹出窗口外的旧记录
        q.pop(0)
    return len(q) >= _FLOOD_MAX_MSGS, len(q)


def _flood_names(customer_id: int) -> set[str]:
    """客户配置的商家/运营名单（60s 缓存）。任何异常都返回空集 = 不误伤。"""
    if not customer_id:
        return set()
    cached = _flood_name_cache.get(customer_id)
    if cached and time.time() - cached[1] < _FLOOD_NAME_TTL:
        return cached[0]
    names: set[str] = set()
    try:
        db = SessionLocal()
        try:
            cfg = (
                db.query(SpeechConfig)
                .filter_by(customer_id=customer_id)
                .order_by(SpeechConfig.id.desc())
                .first()
            )
            if cfg:
                names = parse_flood_names(getattr(cfg, "flood_filter_names", None))
        finally:
            db.close()
    except Exception as e:
        _log.warning(f"[barrage] flood names load failed customer={customer_id}: {e}")
    _flood_name_cache[customer_id] = (names, time.time())
    return names


def parse_flood_names(raw) -> set[str]:
    """解析商家名单字段：支持 JSON 数组 / 换行 / 逗号 / 顿号分隔。

    容忍客户随便怎么填（一坨纯文本也认），反正最终只做精确昵称匹配。
    """
    if not raw:
        return set()
    text = raw if isinstance(raw, str) else str(raw)
    items: list[str] = []
    if text.strip().startswith("["):
        try:
            import json as _json
            arr = _json.loads(text)
            if isinstance(arr, list):
                items = [str(x) for x in arr]
        except Exception:
            items = []
    if not items:
        for sep in ("\n", "\r", ",", "，", "、", ";", "；", "|"):
            text = text.replace(sep, "\n")
        items = text.split("\n")
    return {s.strip() for s in items if s and s.strip()}


# ============================================================
# 设备 ↔ room_id 路由表
# ============================================================

# 内存缓存：避免每次都查 DB（DB 一致性靠 reload_rooms 兜底）
_room_to_device: dict[str, int] = {}  # room_id -> device_id
_device_locks: dict[int, asyncio.Lock] = {}  # device_id -> Lock（串行化同一设备的弹幕处理）


def reload_rooms():
    """从 DB 同步 live_mode=auto 的 device 到内存路由表

    启动时调一次，之后每次收到 WS 消息前自动 check（每 30 秒最多 reload 一次）
    容忍启动竞态：device 表可能还没 ALTER 完成，列不存在就当没设备
    """
    global _room_to_device
    db = SessionLocal()
    try:
        try:
            rows = (
                db.query(Device)
                .filter(Device.live_mode == "auto", Device.live_room_id.isnot(None))
                .all()
            )
        except Exception as e:
            # 启动竞态：device 表还没 ALTER（live_mode 列还不存在）
            _log.warning(f"[reload_rooms] skip (DB not ready): {e}")
            db.rollback()
            return
        new_map: dict[str, int] = {}
        for dev in rows:
            if dev.live_room_id:
                new_map[dev.live_room_id] = dev.id
        if new_map != _room_to_device:
            _log.info(f"[reload_rooms] {len(_room_to_device)} -> {len(new_map)} entries")
            _room_to_device = new_map
    finally:
        db.close()


_last_reload_ts = 0.0


def maybe_reload():
    """节流：30 秒最多 reload 一次"""
    global _last_reload_ts
    now = time.time()
    if now - _last_reload_ts > 30:
        reload_rooms()
        _last_reload_ts = now


# ============================================================
# 跨进程推 TTS（8888 barrage → 8000 主进程）
# ============================================================

# ============================================================
# 跨进程设备在线状态缓存（8888 → 8000 /internal/online）
# ============================================================

# 在线状态缓存：mac -> (is_online, ts)。TTL 10 秒，避免每条弹幕都打 8000
_online_cache: dict[str, tuple[bool, float]] = {}
_ONLINE_TTL = 10.0

# ============================================================
# av96-2：连续离线 → 暂停生成（2026-09-11）
# ============================================================
# 背景（av95 审计）：2026-09-10 当天 572 条消息里有 139 条 TTS 落库为
# `tts_device_offline`（占当日回复的 51%），个别会话（226–230）几乎全军覆没。
# 根因：STEP0 的在线判定走 10s 缓存（_ONLINE_TTL），设备在这 10s 窗口内掉线时
# STEP0 仍判「在线」→ 白跑一趟 LLM（烧 token + 出钱）→ 推到 TTS 才发现设备没了。
#
# 决策（用户 2026-09-11 拍板）：**连续离线即暂停生成** ——
#   * 设备离线时照旧不调 LLM、不扣费，弹幕照常落库（列表可见，标注原因）
#   * 连续 N 次（_OFFLINE_PAUSE_STREAK）判定离线 → 进入「暂停生成」态，
#     此后弹幕只落库不生成；期间每隔 _OFFLINE_RECHECK_SEC 强制穿透缓存重探一次，
#     设备一回来立刻恢复生成（避免一直哑着）
#   * 设备在线一次即清零计数、退出暂停态
_OFFLINE_PAUSE_STREAK = 3          # 连续判定离线达到该次数 → 暂停生成
_OFFLINE_RECHECK_SEC = 60.0        # 暂停期间强制重探间隔（秒）
_offline_state: dict[str, dict] = {}  # mac -> {"streak": int, "paused": bool, "last_recheck": float}
_BARRAGE_IN_EVENTS = {"barrage", "comment", "chat", "danmu"}  # 计入「观众弹幕」的消息类型


def _offline_track(mac: str, online: bool, *, force_recheck: bool = False) -> dict:
    """推进某设备的离线状态机，返回 {"streak","paused","last_recheck"}。

    - online=True：清零 streak、退出 paused（设备已回来）
    - online=False：streak +1；达到阈值后置 paused=True
    - force_recheck=True：忽略 TTL 强制重探一次，用户把握"暂停期间设备是否回来"
      只传在线结果的真假，不在本函数里发网络请求（保持纯函数、易测）
    """
    st = _offline_state.setdefault(mac, {"streak": 0, "paused": False, "last_recheck": 0.0})
    if online:
        if st["streak"] or st["paused"]:
            _log.info(f"[barrage] device={mac} back online → resume generation "
                      f"(was streak={st['streak']} paused={st['paused']})")
        st["streak"] = 0
        st["paused"] = False
    else:
        st["streak"] += 1
        if not st["paused"] and st["streak"] >= _OFFLINE_PAUSE_STREAK:
            st["paused"] = True
            _log.warning(f"[barrage] device={mac} offline x{st['streak']} → "
                         f"PAUSE generation until it returns (recheck every {_OFFLINE_RECHECK_SEC:.0f}s)")
    if force_recheck:
        st["last_recheck"] = time.time()
    return st


async def _is_device_online_uncached(device_mac: str) -> bool:
    """同 _is_device_online，但跳过 10s 缓存强制重探（av96-2）。

    设备刚回来时要立刻恢复生成，不能被 TTL 里缓存的 False 拖住。
    查询失败仍旧 fail-open 返回 True（宁可多生成一条，也不因探测接口故障一直哑着）。
    """
    if not device_mac:
        return False
    try:
        import httpx
        url = f"{settings.main_api_base}/api/xiaozhi/internal/online"
        headers = {"X-Internal-Token": settings.internal_token}
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(url, headers=headers)
        online = False
        if r.status_code == 200:
            data = r.json()
            online = device_mac in (data.get("online_macs") or [])
        _online_cache[device_mac] = (online, time.time())
        return online
    except Exception as e:
        _log.warning(f"[online_check] recheck failed mac={device_mac}: {e} (fail-open)")
        return True


async def _is_device_online(device_mac: str) -> bool:
    """跨进程查 8000 主进程的设备 WS 在线状态（带 10s 缓存）

    设备离线 → 上层直接跳过 LLM/回复，不生成对话记录、不扣费。
    查询失败时放行（fail-open）：宁可多回一条，不能因检查接口故障让弹幕全哑。
    """
    if not device_mac:
        return False
    now = time.time()
    cached = _online_cache.get(device_mac)
    if cached and now - cached[1] < _ONLINE_TTL:
        return cached[0]
    try:
        import httpx
        url = f"{settings.main_api_base}/api/xiaozhi/internal/online"
        headers = {"X-Internal-Token": settings.internal_token}
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(url, headers=headers)
        online = False
        if r.status_code == 200:
            data = r.json()
            online = device_mac in (data.get("online_macs") or [])
        _online_cache[device_mac] = (online, now)
        return online
    except Exception as e:
        _log.warning(f"[online_check] failed mac={device_mac}: {e} (fail-open)")
        return True


async def _push_tts_to_device(device_mac: str, text: str, session_id: int, ref_msg_id: int,
                              voice: str | None = None) -> dict:
    """调 8000 主进程的 /internal/xiaozhi/speak，把 AI 回复推给设备 TTS 播音

    voice: 客户自选音色 / 角色按当前服务商映射的音色（tts_voices.resolve_device_voice），None = 服务商默认

    返回：
      {"delivered": True,  "frames": N}        — 设备在线，已推送
      {"delivered": False, "reason": "..."}    — 设备离线 / TTS 失败 / 配置缺失

    失败永远不抛异常：弹幕流程已经落库，播音是锦上添花，不能因为播音失败
    把整条弹幕流程崩掉。
    """
    if not settings.internal_token:
        return {"delivered": False, "reason": "no_internal_token_configured"}
    if not text or not device_mac:
        return {"delivered": False, "reason": "empty_text_or_mac"}
    try:
        import httpx
        url = f"{settings.main_api_base}/api/xiaozhi/internal/speak"
        payload = {
            "mac": device_mac,
            "text": text,
            "session_id": session_id,
            "ref_msg_id": ref_msg_id,
        }
        if voice:
            payload["voice"] = voice
        headers = {"X-Internal-Token": settings.internal_token}
        # av64f：8000 侧已改为"逐句流式合成"（不等播放完才返回），
        # 响应耗时 ≈ 全部句子合成时间：453 字长文案约 20-25s，普通回复 1-2s。
        # 旧 15s 超时会把长文案误判成 exception（音频实际正常播出）。给 90s 余量。
        async with httpx.AsyncClient(timeout=90.0) as client:
            r = await client.post(url, json=payload, headers=headers)
        if r.status_code == 200:
            data = r.json()
            if data.get("ok") and data.get("delivered"):
                return {"delivered": True, "frames": data.get("frames", 0)}
            return {"delivered": False, "reason": data.get("reason", "unknown")}
        elif r.status_code == 401:
            return {"delivered": False, "reason": "bad_token"}
        elif r.status_code == 404:
            return {"delivered": False, "reason": "unknown_device_404"}
        else:
            return {"delivered": False, "reason": f"http_{r.status_code}"}
    except Exception as e:
        _log.warning(f"[push_tts] exception mac={device_mac}: {e}")
        return {"delivered": False, "reason": "exception"}


# ============================================================
# 弹幕处理流水线
# ============================================================

async def process_barrage(device_id: int, room_id: str, user_nick: str, content: str,
                          device_mac: str = "", user_id: str = "", msg_type: str = "barrage"):
    """处理一条弹幕：设备在线检查 → 余额检查 → 调 LLM → 推 TTS → 落库

    2026-08-29 反馈修复（弹幕列表为空）：
    - 设备离线：弹幕照样采集落库（列表能看到，标注 device_offline），只跳过 LLM 回复
    - 设备在线：LLM → TTS；TTS 失败也落库（reply.error 记原因）

    msg_type（av96-2）：消息类型，默认 barrage（观众弹幕）。只有观众弹幕才走
    「强制穿透缓存实探在线」——礼物/进入等事件量大且不需要那么实时。"""
    _log.info(f"[barrage] START device={device_id} room={room_id} nick={user_nick!r} content={content!r}")

    # ---- STEP0: 设备在线检查 ----
    # 2026-08-29 反馈修复：设备离线时**照样采集落库**（观众弹幕要显示在直播助手里），
    # 只是跳过 LLM 回复（不烧钱）并在页面上标注「设备离线未回复」。
    # 钱款痕迹不受影响。
    # av96-2（2026-09-11）：加「连续离线 → 暂停生成」状态机，并对**观众弹幕**
    # 强制穿透 10s 缓存实探一次 —— 避免设备在缓存窗口内掉线却白跑 LLM（av95 审计
    # 139 条 tts_device_offline 的主因）。
    device_online = True
    _offline_note = None
    if device_mac:
        _is_viewer_barrage = (msg_type or "barrage") in _BARRAGE_IN_EVENTS
        if _is_viewer_barrage:
            device_online = await _is_device_online_uncached(device_mac)
        else:
            device_online = await _is_device_online(device_mac)
        _st = _offline_track(device_mac, device_online)
        if _st.get("paused"):
            # 暂停生成态：只落库不生成。但每 _OFFLINE_RECHECK_SEC 重探一次，
            # 设备一回来立刻恢复（否则设备回来了这边还在哑着）。
            if time.time() - _st.get("last_recheck", 0.0) >= _OFFLINE_RECHECK_SEC:
                _recheck = await _is_device_online_uncached(device_mac)
                _st = _offline_track(device_mac, _recheck, force_recheck=True)
                _log.info(f"[barrage] offline recheck mac={device_mac} online={_recheck} "
                          f"→ paused={_st.get('paused')}")
                if _recheck:
                    device_online = True
    else:
        device_online = False
        # 2026-09-26 新增（任务511）：空 device_mac 会让**每一条**弹幕都落成
        # "设备离线 → capture-only"，静默丢弃观众提问。这是最隐蔽的一类故障：
        # 日志无 ERROR、UI 只是不回复，所以能潜伏很久（实测历史容器 8294 条）。
        # 此处显式 WARN，无论调用方是谁，只要空 MAC 就必须吵出来。
        _log.warning(
            f"[barrage] device_mac 为空 → 强制判为离线（capture-only，不进 LLM）"
            f" device={device_id} room={room_id} nick={user_nick!r} msg_type={msg_type!r}。"
            f"调用方漏传 device_mac 是根因，请检查 cloud_collector.push_barrage_to_main。"
        )
    if not device_online:
        _note = f"device_offline_paused_x{_offline_state.get(device_mac or '', {}).get('streak', 0)}" \
            if (device_mac and _offline_state.get(device_mac, {}).get("paused")) else "device_offline"
        _log.info(
            f"[barrage] device={device_id} offline → capture-only, no LLM "
            f"(nick={user_nick!r} note={_note})"
        )
        db_msg0 = SessionLocal()
        try:
            sess0 = (
                db_msg0.query(LiveDialogSession)
                .filter_by(device_id=device_id, closed_at=None)
                .order_by(LiveDialogSession.id.desc())
                .first()
            )
            if not sess0:
                # 开启直播助手时已建会话；若确实没有（异常），补建一个，保证弹幕不丢
                _dev0 = db_msg0.query(Device).get(device_id)  # noqa: SQLAlchemy1.4 get
                sess0 = LiveDialogSession(device_id=device_id,
                                          customer_id=getattr(_dev0, "customer_id", None),
                                          room_id=room_id)
                db_msg0.add(sess0)
                db_msg0.flush()
                _log.info(f"[barrage] offline-capture created fallback session {sess0.id}")
            db_msg0.add(LiveDialogMessage(
                session_id=sess0.id,
                msg_type="barrage",
                direction="in",
                user_nick=user_nick or "匿名",
                content=content,
                error=_note,
            ))
            sess0.barrage_count = (sess0.barrage_count or 0) + 1
            sess0.last_active_at = datetime.utcnow()
            db_msg0.commit()
            _log.info(f"[barrage] STEP0 committed offline capture device={device_id} nick={user_nick!r}")
        except Exception:
            db_msg0.rollback()
            _log.exception(f"[barrage] offline capture failed device={device_id}")
        finally:
            db_msg0.close()
        return

    if device_id not in _device_locks:
        _device_locks[device_id] = asyncio.Lock()
    try:
        async with _device_locks[device_id]:
            # 双开 db session：一条写对话、一条写 LLM 订单（避免互相阻塞）
            db_msg = SessionLocal()
            db_llm = SessionLocal()
            try:
                dev: Device | None = db_msg.query(Device).filter_by(id=device_id).first()
                if not dev or dev.customer_id is None:
                    _log.warning(f"[barrage] device_id={device_id} not found or not bound")
                    return
                cust: Customer | None = db_msg.query(Customer).filter_by(id=dev.customer_id).first()
                if not cust:
                    _log.warning(f"[barrage] customer missing for device_id={device_id}")

                # ---- STEP1.2: 黑名单过滤（功能⑧，2026-09-01）----
                # 拉黑用户：弹幕/礼物/点赞全部静默丢弃（不落库、不调 LLM、不扣费）
                if is_blacklisted(db_msg, dev.customer_id, user_nick, user_id):
                    _log.info(
                        f"[barrage] BLACKLIST drop device={device_id} "
                        f"nick={user_nick!r} user_id={user_id!r} content={content!r}"
                    )
                    return
                _log.info(f"[barrage] STEP1 dev={dev.id} cust={cust.id}")

                # ---- STEP1.3 导播 pre-pass（2026-09-03 stage A）：暂停/屏蔽词/关键词直读 ----
                # 让专家模式导播方案（direct_plan_json）在弹幕运行时真正生效。任一步骤失败
                # 都退回下方正常 LLM 链路，绝不让导播规则把整条弹幕流程搞挂。
                try:
                    from app.services.director import (
                        load_plan, is_paused, chat_should_block, chat_keyword_reply, speak as _dspeak,
                    )
                    _plan = load_plan(db_msg, dev.id)

                    # (a) 关播/暂停门控（2026-09-06 av69 bug：关播后设备仍在说话）。
                    #   弹幕 AI 回复只在「直播间处于 AI 直播(auto)」时才允许触发；
                    #   - 关播(off)：不再调 LLM/推 TTS/扣费，弹幕照常采集落库(note=stopped)
                    #   - 开播但暂停(paused)：同样只采集不回复(note=paused)
                    #   - manual「老板说」属人工例外，由 8000 internal/speak 侧放行，与本闸无关。
                    _dev_live = getattr(dev, "live_mode", "off") == "auto"
                    if not _dev_live:
                        _log.info(
                            f"[barrage] NOT_LIVE device={device_id} live_mode={dev.live_mode!r} "
                            f"→ capture-only (nick={user_nick!r} content={content!r})"
                        )
                        try:
                            _persist_capture_only(db_msg, device_id, room_id, user_nick, content,
                                                  note="stopped")
                        except Exception:
                            db_msg.rollback()
                            _log.exception(f"[barrage] stopped capture failed device={device_id}")
                        return
                    if is_paused(db_msg, dev.id):
                        _log.info(
                            f"[barrage] PAUSED device={device_id} → capture-only "
                            f"(nick={user_nick!r} content={content!r})"
                        )
                        try:
                            _persist_capture_only(db_msg, device_id, room_id, user_nick, content,
                                                  note="paused")
                        except Exception:
                            db_msg.rollback()
                            _log.exception(f"[barrage] paused capture failed device={device_id}")
                        return

                    # (b) 屏蔽词过滤：命中 chat_blockwords 的弹幕静默丢弃（不落库、不回复）
                    _bw = chat_should_block(_plan, content)
                    if _bw:
                        _log.info(
                            f"[barrage] BLOCKWORD drop device={device_id} word={_bw!r} "
                            f"nick={user_nick!r} content={content!r}"
                        )
                        return

                    # (c) 关键词直读：命中 chat_keywords → 用固定回复直接 TTS（零 LLM、零扣费）
                    _kreply = chat_keyword_reply(_plan, content)
                    if _kreply:
                        _log.info(
                            f"[barrage] KEYWORD device={device_id} nick={user_nick!r} "
                            f"content={content!r} → fixed={_kreply!r}"
                        )
                        try:
                            _persist_capture_only(db_msg, device_id, room_id, user_nick, content,
                                                  note=None)
                        except Exception:
                            db_msg.rollback()
                            _log.exception(f"[barrage] keyword barrage capture failed device={device_id}")
                        await _dspeak(db_msg, dev, _kreply, module="chat_keyword", msg_type="reply")
                        return
                except Exception as _e:
                    _log.warning(f"[barrage] director pre-pass failed (fallback to LLM) device={device_id}: {_e}")

                # ---- STEP1.5: 余额前置检查（余额不足：不调 LLM、不记对话）----
                if (cust.balance_cents or 0) < 1:
                    _log.info(
                        f"[barrage] SKIP device={device_id} customer={cust.id} "
                        f"balance={cust.balance_cents} insufficient, no LLM no record (nick={user_nick!r})"
                    )
                    return

                # ---- STEP1.8: 花钱前最后一道在线复核（av96-2）----
                # STEP0 → STEP2 之间要查设备/客户/黑名单/余额/话术库，耗时可能到秒级；
                # STEP0 的在线判定又是 10s 缓存（且设备可能刚好在这几十毫秒内掉线）。
                # 设备不在线还去调 LLM = 白烧 token + 白出钱 + 必然 tts_device_offline。
                # 这里再实探一次，离线就只落库不生成。查询失败 fail-open（不误伤）。
                if device_mac:
                    _pre_ok = await _is_device_online_uncached(device_mac)
                    _offline_track(device_mac, _pre_ok)
                    if not _pre_ok:
                        _log.info(
                            f"[barrage] device={device_mac} went offline before LLM → "
                            f"skip generation (nick={user_nick!r})"
                        )
                        _persist_capture_only(
                            db_msg, device_id, room_id, user_nick, content,
                            note="device_offline_pre_llm",
                        )
                        return

                # ---- STEP2: 调 LLM（先不落库，等设备播出后再写对话）----
                # 2026-08-29：人设+卖货三步规则统一走 build_system_prompt
                # （角色人设或客户自定义 + 互动规则/弹幕三步规则强制注入 + 话术库产品知识）
                # 2026-09-07：AI 角色页下线，人设改由直播话术配置 SpeechConfig.persona_prompt 承载
                from app.services.role_prompts import (
                    build_system_prompt, device_speech_persona,
                )
                from sqlalchemy import or_ as _or_script
                script_lines = []
                try:
                    from app.models import ScriptItem
                    # av78 修复：弹幕回复只注入「本场上架商品集」的话术，绝不整库注入。
                    # （旧实现会把客户所有历史残留商品如"拉线绘画机器人"的启用话术都塞进
                    #   system prompt → 讲金骏眉讲到一半串到别的产品。）
                    from app.services.live_product_set import live_script_products
                    live_names = live_script_products(db_msg, dev)
                    if live_names:
                        scripts = (
                            db_msg.query(ScriptItem)
                            .filter(ScriptItem.enabled == True)  # noqa: E712
                            .filter(_or_script(ScriptItem.customer_id == dev.customer_id,
                                               ScriptItem.customer_id.is_(None)))  # 本客户 + 平台预置话术
                            .filter(ScriptItem.product_name.in_(live_names))
                            .order_by(ScriptItem.sort_order.asc(), ScriptItem.id.asc())
                            .all()
                        )
                        if scripts:
                            script_lines = [f"【{s.product_name}·{s.title}】{s.content}" for s in scripts]
                            _log.info(f"[barrage] inject scripts n={len(scripts)} customer={dev.customer_id} "
                                      f"live_products={live_names}")
                    else:
                        _log.info(f"[barrage] no live product set, skip script inject "
                                  f"customer={dev.customer_id} device={getattr(dev, 'id', None)}")
                except Exception as e:
                    _log.warning(f"[barrage] inject scripts failed (non-fatal): {e}")
                system_prompt = build_system_prompt(
                    getattr(dev, "ai_role", None) or "默认助手",
                    product_context="\n".join(script_lines),
                    custom_prompt=getattr(dev, "custom_prompt", None)
                    if getattr(dev, "role_prompt_mode", "preset") == "custom" else None,
                    persona_prompt=device_speech_persona(db_msg, dev),
                    sales_mode=getattr(dev, "sales_mode", None),
                    # av96：规格/价格数字纪律只在这条实时弹幕链路注入。
                    # av95 审计发现 AI 把商家脚本「拍一发三/三支60g」讲成「9块9发5瓶/100克」，
                    # 规格口径自相矛盾涉嫌虚假宣传 —— 观众问数字时只能照抄在售商品填写的规格。
                    spec_discipline=True,
                )
                try:
                    from app.services import wallet as wallet_svc
                    # av85：实时弹幕回复默认 timeout=30 会 Read timed out（qwen3.7-flash 推理
                    # 模型单次完整回复实测 >30s），超时被掐断 → call_llm 把报错串塞进 text 返回，
                    # 下面没识别前缀会真口播给观众（Bug A）。放大到 180s，避免超时掐断。
                    result = await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda: llm_svc.call_llm(
                            db_llm,
                            customer_id=cust.id,
                            device_id=dev.id,
                            prompt=content,
                            system_prompt=system_prompt,
                            timeout=180,
                        ),
                    )
                    # av71/av85：真实调用失败不抛异常，而是 text 以 `[LLM 异常：` 开头。
                    # 必须识别并当失败跳过（不播音、不把报错当回复落库），与下方 Exception 路径同语义。
                    if not result.text or (result.text or "").strip().startswith("[LLM 异常"):
                        _log.warning(
                            f"[barrage] LLM fail prefix, skip speak device={device_id} "
                            f"nick={user_nick!r} text={(result.text or '')[:80]!r}"
                        )
                        db_llm.commit()
                        return
                    reply_text = result.text
                    prompt_tokens = result.prompt_tokens
                    completion_tokens = result.completion_tokens
                    amount_cents = result.amount_cents
                    error = None
                except wallet_svc.InsufficientBalance:
                    # deduct 阶段失败：LLM 没写订单，直接跳过，不记对话
                    _log.info(f"[barrage] SKIP device={device_id} LLM insufficient balance (nick={user_nick!r})")
                    return
                except Exception as e:
                    # LLM 调用异常：未播音，不记对话（llm_order 内部已处理的除外）
                    _log.exception(f"[barrage] LLM error, skip record: {e}")
                    db_llm.commit()  # 若 call_llm 内部已写订单仍保留账目
                    return
                _log.info(f"[barrage] STEP2 LLM ok tokens={prompt_tokens}+{completion_tokens} cents={amount_cents}")

                # ---- STEP2.5: 合规红线（av96 起：先降级重试，仍不合规才拦截）----
                # 2026-09-11 决策（av95 审计驱动）：命中违规词**不再整条丢弃**。
                # 旧行为把观众的问题连着答案一起吞掉（如问"粘得牢固吗"被拦），
                # 既冷场又没回答观众。新策略：把违规词换成安全同义说法后照常播，
                # 只有替换后仍踩线（残余违规词无可替换说法）才走拦截分支。
                from app.services import compliance
                _violations = compliance.check_text(reply_text)
                _downgraded_from: list[str] = []
                _downgraded_ok = False
                if _violations:
                    _downgraded_from = [v["word"] for v in _violations]
                    _safe_text, _replaced = compliance.downgrade_text(reply_text)
                    _still = compliance.check_text(_safe_text)
                    _log.info(
                        f"[barrage] COMPLIANCE downgrade device={device_id} "
                        f"user={user_nick!r} words={_downgraded_from!r} replaced={_replaced!r} "
                        f"still={[v['word'] for v in _still]!r}"
                    )
                    if _still or not (_safe_text or "").strip():
                        # 降级后仍有违规词（或整句被替换空）→ 放弃，走拦截分支
                        words = "、".join(_downgraded_from)
                        _log.warning(
                            f"[barrage] COMPLIANCE blocked after downgrade device={device_id} "
                            f"user={user_nick!r} words={words!r} reply={reply_text[:80]!r}"
                        )
                    else:
                        # 降级成功：继续往下播，只在落库时标注 av96_downgrade 留痕
                        reply_text = _safe_text
                        _downgraded_ok = True

                if _violations and not _downgraded_ok:
                    words = "、".join(_downgraded_from)
                    # 落一条被拦截的 AI 回复（显示拦截提示，不推 TTS；扣费保留，因为 LLM 已生成）
                    try:
                        sess_c = (
                            db_msg.query(LiveDialogSession)
                            .filter_by(device_id=device_id, closed_at=None)
                            .order_by(LiveDialogSession.id.desc())
                            .first()
                        )
                        if not sess_c:
                            sess_c = LiveDialogSession(
                                device_id=device_id, customer_id=cust.id,
                                room_id=room_id, live_url=dev.live_url,
                            )
                            db_msg.add(sess_c)
                            db_msg.flush()
                        bm = LiveDialogMessage(
                            session_id=sess_c.id, msg_type="barrage", direction="in",
                            user_nick=user_nick or "匿名", content=content,
                        )
                        db_msg.add(bm)
                        db_msg.flush()
                        db_msg.add(LiveDialogMessage(
                            session_id=sess_c.id, msg_type="reply", direction="out",
                            content=f"⚠️ 本条回复含违规表述（{words}），已按合规红线拦截，未播出",
                            reply_to_msg_id=bm.id,
                            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                            amount_cents=amount_cents,
                            error=f"compliance_{words}",
                        ))
                        sess_c.barrage_count = (sess_c.barrage_count or 0) + 1
                        sess_c.reply_count = (sess_c.reply_count or 0) + 1
                        sess_c.total_prompt_tokens = (sess_c.total_prompt_tokens or 0) + prompt_tokens
                        sess_c.total_completion_tokens = (sess_c.total_completion_tokens or 0) + completion_tokens
                        sess_c.total_amount_cents = (sess_c.total_amount_cents or 0) + amount_cents
                        sess_c.last_active_at = datetime.utcnow()
                        dev.live_last_msg_at = datetime.utcnow()
                        db_msg.add(AuditLog(
                            actor_type="device", actor_id=dev.id,
                            action="live_barrage_compliance",
                            target=f"room={room_id}",
                            detail=f"words={words} cents={amount_cents}",
                        ))
                        db_msg.commit()
                    except Exception:
                        db_msg.rollback()
                        _log.exception("[barrage] compliance record failed")
                    db_llm.commit()
                    return

                # ---- STEP3: 推 TTS（设备说话；音色=客户自选/角色按当前服务商映射）----
                from app.services.tts_voices import resolve_device_voice
                speak_status = await _push_tts_to_device(
                    device_mac=dev.mac,
                    text=reply_text,
                    session_id=0,      # 对话此时还没落库，稍后播出成功再写
                    ref_msg_id=0,
                    voice=resolve_device_voice(None, dev),  # None 只跳过 DB 查询，走角色映射
                )
                # 2026-08-29 反馈修复：TTS 未送达也落库（弹幕+AI 回复照常显示，
                # error 字段标注原因，页面上能看到）；只有 device_offline 之外的
                # 硬失败（如 unknown_device）才真正跳过。
                if not speak_status["delivered"]:
                    reason = speak_status.get("reason") or "unknown"
                    if reason in ("unknown_device_404", "bad_token"):
                        db_llm.commit()
                        _log.info(
                            f"[barrage] SKIP record: TTS hard-fail reason={reason} (llm_order kept, no dialog)"
                        )
                        return
                    error = f"tts_{reason}"
                    _log.info(
                        f"[barrage] STEP3 TTS not delivered reason={reason} → 记录对话(error={error})"
                    )
                else:
                    _log.info(f"[barrage] STEP3 TTS delivered frames={speak_status.get('frames', 0)} → 记录对话")

                # av96：合规降级留痕（本条回复播出前做过违规词安全替换）
                if _downgraded_ok and _downgraded_from:
                    error = "av96_downgrade:" + "、".join(_downgraded_from)

                # ---- STEP4: 设备已播出 → 现在才落库 ----
                session: LiveDialogSession | None = (
                    db_msg.query(LiveDialogSession)
                    .filter_by(device_id=device_id, closed_at=None)
                    .order_by(LiveDialogSession.id.desc())
                    .first()
                )
                if not session:
                    session = LiveDialogSession(
                        device_id=device_id,
                        customer_id=cust.id,
                        room_id=room_id,
                        live_url=dev.live_url,
                    )
                    db_msg.add(session)
                    db_msg.flush()
                    _log.info(f"[barrage] new live session {session.id} for device={device_id} room={room_id}")

                barrage_msg = LiveDialogMessage(
                    session_id=session.id,
                    msg_type="barrage",
                    direction="in",
                    user_nick=user_nick or "匿名",
                    content=content,
                )
                db_msg.add(barrage_msg)
                db_msg.flush()  # 拿 barrage_msg.id 给 reply 关联
                barrage_msg_id = barrage_msg.id

                reply_msg = LiveDialogMessage(
                    session_id=session.id,
                    msg_type="reply",
                    direction="out",
                    content=reply_text,
                    reply_to_msg_id=barrage_msg_id,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    amount_cents=amount_cents,
                    error=error,
                )
                db_msg.add(reply_msg)

                session.barrage_count = (session.barrage_count or 0) + 1
                session.reply_count = (session.reply_count or 0) + 1
                session.total_prompt_tokens = (session.total_prompt_tokens or 0) + prompt_tokens
                session.total_completion_tokens = (session.total_completion_tokens or 0) + completion_tokens
                session.total_amount_cents = (session.total_amount_cents or 0) + amount_cents
                session.last_active_at = datetime.utcnow()
                dev.live_last_msg_at = datetime.utcnow()

                db_msg.add(AuditLog(
                    actor_type="device", actor_id=dev.id,
                    action="live_barrage_reply",
                    target=f"room={room_id} session={session.id}",
                    detail=f"barrage_id={barrage_msg_id} tokens={prompt_tokens}+{completion_tokens} cents={amount_cents} frames={speak_status.get('frames', 0)} tts_error={error or 'ok'}",
                ))
                db_msg.commit()
                db_llm.commit()
                _log.info(
                    f"[barrage] STEP4 committed session={session.id} barrage_id={barrage_msg_id} "
                    f"device={device_id} room={room_id} user={user_nick!r} content={content!r} → reply={reply_text!r}"
                )

            finally:
                db_msg.close()
                db_llm.close()
    except Exception as e:
        _log.exception(f"[barrage] CRASHED device={device_id} nick={user_nick!r}: {e}")
        raise
    _log.info(f"[barrage] END device={device_id} nick={user_nick!r}")


# ============================================================
# 导播 pre-pass 辅助（2026-09-03 stage A）
# ============================================================

def _persist_capture_only(db, device_id: int, room_id: str, user_nick: str, content: str,
                          note: str = ""):
    """把一条入向弹幕落为 barrage(in)（不触发 AI）。找不到开放会话则补建。"""
    _dev = db.query(Device).filter_by(id=device_id).first()
    sess = (
        db.query(LiveDialogSession)
        .filter_by(device_id=device_id, closed_at=None)
        .order_by(LiveDialogSession.id.desc())
        .first()
    )
    if not sess:
        sess = LiveDialogSession(
            device_id=device_id,
            customer_id=getattr(_dev, "customer_id", None) if _dev else None,
            room_id=room_id,
        )
        db.add(sess)
        db.flush()
    db.add(LiveDialogMessage(
        session_id=sess.id, msg_type="barrage", direction="in",
        user_nick=user_nick or "匿名", content=content,
        error=note or None,
    ))
    sess.barrage_count = (sess.barrage_count or 0) + 1
    sess.last_active_at = datetime.utcnow()
    if _dev:
        _dev.live_last_msg_at = datetime.utcnow()
    db.commit()


async def _director_gate(dev) -> bool:
    """导播事件播音的廉价前置闸：live_mode=auto 且未暂停才值得为它开任务。
    （pause 检查用的是 WS 会话内存里的 dev.live_paused，够快；真正播音前 director.speak
     还会再直查 DB 一次兜底。）"""
    if not dev or getattr(dev, "live_mode", "off") != "auto":
        return False
    return not bool(getattr(dev, "live_paused", False))


async def _director_event_fire(device_id: int, event_kind: str, **kw):
    """让导播执行器对一条进入/点赞/关注/礼物事件播音（welcome/like/follow/gift 模块）。

    独立开一个 DB session（事件 fire-and-forget，不能复用 WS 接收循环的 db session）。
    event_kind ∈ enter/like/follow/gift → director.on_enter/on_like/on_follow/on_gift。
    """
    _db = SessionLocal()
    try:
        dev = _db.query(Device).filter_by(id=device_id).first()
        if not dev or dev.customer_id is None:
            return
        from app.services.director import load_plan, on_enter, on_like, on_follow, on_gift
        plan = load_plan(_db, dev.id)
        if event_kind == "enter":
            await on_enter(_db, dev, plan, kw.get("nick", "匿名"), kw.get("uid", ""))
        elif event_kind == "like":
            await on_like(_db, dev, plan, kw.get("nick", "匿名"),
                          int(kw.get("like_cnt", 1) or 1), kw.get("uid", ""))
        elif event_kind == "follow":
            await on_follow(_db, dev, plan, kw.get("nick", "匿名"), kw.get("uid", ""))
        elif event_kind == "gift":
            await on_gift(_db, dev, plan, kw.get("nick", "匿名"),
                          kw.get("gift_name", "礼物"), int(kw.get("gift_count", 1) or 1),
                          kw.get("uid", ""))
    except Exception as e:
        _log.warning(f"[director] event_fire {event_kind} device={device_id} failed: {e}")
    finally:
        _db.close()


# ============================================================
# 礼物/关注事件落库（只记录展示，不进 AI 回答流程）
# ============================================================

async def _record_event_async(*args, **kw):
    """把同步的 record_event 丢到 executor 跑，避免 event loop 被 DB 写阻塞 / create_task 传 None 报错。"""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: record_event(*args, **kw))


def record_event(device_id: int, room_id: str, event_type: str, user_nick: str, content: str,
                 gift_count: int = 0, user_id: str = "", note: str = ""):
    """把礼物/关注/被过滤弹幕事件写到 live_dialog_message（direction=in）

    找不到开放中的 session 时静默跳过：事件展示以活跃会话为准，不凭空造会话。
    黑名单用户的事件直接丢弃（功能⑧，2026-09-01）。

    note（av96-3）：落库到 error 列的原因标注（如 flood_name / flood_repeat_x9），
    让客户在直播助手列表里能看出「这条为什么没被 AI 回复」。
    """
    db = SessionLocal()
    try:
        # ---- 黑名单过滤：拉黑用户的礼物/关注不入库 ----
        _dev = db.query(Device).filter_by(id=device_id).first()
        if _dev and _dev.customer_id and is_blacklisted(db, _dev.customer_id, user_nick, user_id):
            _log.info(
                f"[event] BLACKLIST drop {event_type} device={device_id} "
                f"nick={user_nick!r} user_id={user_id!r}"
            )
            return
        sess = (
            db.query(LiveDialogSession)
            .filter_by(device_id=device_id, closed_at=None)
            .order_by(LiveDialogSession.id.desc())
            .first()
        )
        if not sess:
            _log.info(f"[event] skip device={device_id} no active session ({event_type} nick={user_nick!r})")
            return
        db.add(LiveDialogMessage(
            session_id=sess.id,
            msg_type=event_type,      # gift / follow
            direction="in",
            user_nick=user_nick or "匿名",
            content=content,
            gift_count=gift_count or None,
            error=note or None,
        ))
        sess.last_active_at = datetime.utcnow()
        db.commit()
        _log.info(f"[event] {event_type} device={device_id} nick={user_nick!r} content={content!r}")
    except Exception as e:
        db.rollback()
        _log.warning(f"[event] record failed: {e}")
    finally:
        db.close()


# ============================================================
# 无弹幕轮播调度器（2026-08-29，《音色设置.txt》第二步）
# 直播中若超过 carousel_interval 秒没有任何弹幕/AI发言，按客户在客户中心
# 勾选的商品顺序循环讲品：优先直接播话术库里该商品启用的话术（零成本零延迟），
# 话术缺失时才实时 LLM 生成一段 30 秒讲解（带人设）。游标存 device.carousel_index。
# ============================================================

async def carousel_loop():
    """每 15s 扫一轮开直播且配了轮播商品的设备，冷场则讲下一品"""
    _log.info("[carousel] scheduler started")
    while True:
        try:
            await asyncio.sleep(15)
            db = SessionLocal()
            try:
                now = datetime.utcnow()
                # 开播中 + 配了轮播商品 + 设备在线 的都检查一遍
                devs = (
                    db.query(Device)
                    .filter(Device.live_mode == "auto")  # 开始直播后置 auto
                    .filter(Device.anti_cold_enabled == True)  # noqa: E712  # 防冷场开关（2026-09-03 console）
                    .filter(Device.carousel_product_ids.isnot(None))
                    .filter(Device.carousel_product_ids != "")
                    .all()
                )
                for dev in devs:
                    try:
                        mac = dev.mac or dev.device_id
                        if not mac or not await _is_device_online(mac):
                            continue
                        # 2026-09-03 暂停软开关：轮播讲品属于主动播报，暂停时跳过
                        from app.services.director import is_paused
                        if is_paused(db, dev.id):
                            continue
                        interval = max(30, int(getattr(dev, "carousel_interval", 60) or 60))
                        # 触发基准：cold=最近弹幕/AI发言（冷场才讲）；fixed=上次轮播（固定节奏定时讲，2026-09-01）
                        mode = (getattr(dev, "carousel_mode", "cold") or "cold").strip()
                        if mode == "fixed":
                            last_round = (
                                db.query(LiveDialogMessage)
                                .join(LiveDialogSession, LiveDialogMessage.session_id == LiveDialogSession.id)
                                .filter(LiveDialogSession.device_id == dev.id,
                                        LiveDialogMessage.user_nick == "轮播")
                                .order_by(LiveDialogMessage.id.desc())
                                .first()
                            )
                            if last_round:
                                last = last_round.created_at
                            else:
                                last = dev.live_started_at or dev.live_last_msg_at
                        else:
                            last = dev.live_last_msg_at or dev.live_started_at
                        if not last:
                            continue
                        idle_secs = (now - last).total_seconds()
                        if idle_secs < interval:
                            continue
                        # 触发条件达标 → 讲下一品
                        await _speak_next_product(db, dev, mac)
                    except Exception as e:
                        _log.warning(f"[carousel] device={dev.id} round failed: {e}")
                        continue
            finally:
                db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("[carousel] loop error")
            await asyncio.sleep(15)


def _pick_products(dev) -> list[str]:
    """解析设备配置的轮播商品列表（顺序 = 客户勾选顺序）"""
    raw = getattr(dev, "carousel_product_ids", None) or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


# av80 逐条播：每(设备,商品)独立游标，一次只取该商品的一条话术，一轮一条（对齐参考站，
# 绝不整段拼接）。游标只存内存——8888 重启会清零，但轮播每 15s 都重扫，影响极小。
_carousel_item_cursor: dict[tuple, int] = {}


def _pick_one_script_for_product(db, customer_id: int, product: str, dev_id: int):
    """取话术库里该商品启用的话术中的**一条**（type=fixed/generated），按 (设备,商品) 游标一轮一条。

    返回 ScriptItem 行；该商品一条启用话术都没有时返回 None（调用方走 LLM 兜底）。
    含 customer_id IS NULL 的平台预置话术。
    """
    from app.models import ScriptItem
    from sqlalchemy import or_ as _or_script
    rows = (
        db.query(ScriptItem)
        .filter(_or_script(ScriptItem.customer_id == customer_id,
                           ScriptItem.customer_id.is_(None)))  # 本客户 + 平台预置话术
        .filter(ScriptItem.enabled == True)  # noqa: E712
        .filter(ScriptItem.product_name == product)
        .order_by(ScriptItem.sort_order.asc(), ScriptItem.id.asc())
        .all()
    )
    if not rows:
        return None
    key = (dev_id, product)
    idx = (_carousel_item_cursor.get(key, 0)) % len(rows)
    _carousel_item_cursor[key] = idx + 1  # 游标前进，模 len 在读取时兜底
    return rows[idx]


async def _speak_next_product(db, dev, mac: str):
    """让设备按轮播顺序讲下一个商品（话术优先，无话术 LLM 生成）"""
    from app.services.role_prompts import (
        build_system_prompt, device_speech_persona,
    )
    products = _pick_products(dev)
    if not products:
        return
    idx = (dev.carousel_index or 0) % len(products)
    product = products[idx]
    dev.carousel_index = idx + 1  # 游标前进（模 len 在读取时兜底）

    # 1) 话术库逐条直取（av80：一次只取一条，绝不再整段拼接，对齐参考站）
    #    type=fixed → content 完整成品直接念；type=generated → content 是简短提纲，发声前 LLM 扩写
    from app.services import compliance
    from app.services.director import _expand_generated
    item = _pick_one_script_for_product(db, dev.customer_id, product, dev.id)
    if item is not None:
        item_type = (item.type or "fixed").strip()
        if item_type == "generated":
            text = await _expand_generated(db, dev, item.content or "")
            source = "script:gen"
        else:
            text = (item.content or "").strip()
            source = "script:fixed"
        if not text:
            return
        # av96：话术库素材先降级（把违规词换成安全同义说法），仍踩线才放弃这条话术。
        # 素材在生成期就该是干净的，这里是最后一道兜底。
        if compliance.has_violation(text):
            text2, rep = compliance.downgrade_text(text)
            if compliance.has_violation(text2) or not text2.strip():
                _log.warning(f"[carousel] COMPLIANCE blocked script device={dev.id} product={product!r} words={rep!r}")
                return
            _log.info(f"[carousel] COMPLIANCE downgraded script device={dev.id} product={product!r} words={rep!r}")
            text = text2
    else:
        # 2) 该商品话术库无启用条目 → 实时 LLM 生成（带人设、30 秒结构化讲解）
        from app.services import llm as llm_svc
        cust_id = dev.customer_id
        system_prompt = build_system_prompt(
            getattr(dev, "ai_role", None) or "默认助手",
            product_context=f"【{product}】（话术库暂无该商品话术，仅根据商品名介绍，不确定的信息不要编造，引导观众评论询问）",
            custom_prompt=getattr(dev, "custom_prompt", None)
            if getattr(dev, "role_prompt_mode", "preset") == "custom" else None,
            persona_prompt=device_speech_persona(db, dev),
            sales_mode=getattr(dev, "sales_mode", None),
        )
        prompt = (
            f"现在是无人弹幕的轮播讲品时间。请以你的人设语气，用一段不超过30秒的口播介绍商品「{product}」："
            f"开头用「亲爱的朋友们~」，中间讲 2-3 个卖点和一个生活化使用场景（不确定的细节不要编造，"
            f"引导观众评论区提问），结尾鼓励大家评论互动。"
        )
        try:
            def _call():
                s2 = SessionLocal()
                try:
                    return llm_svc.call_llm(
                        s2, customer_id=cust_id, device_id=dev.id,
                        prompt=prompt, system_prompt=system_prompt,
                    )
                finally:
                    s2.close()
            result = await asyncio.get_event_loop().run_in_executor(None, _call)
            text = result.text
            source = f"llm({result.amount_cents}c)"
            # av96：LLM 生成文案命中违规词 → 降级重试（安全同义替换），仍踩线才放弃
            if compliance.has_violation(text):
                text2, rep = compliance.downgrade_text(text)
                if compliance.has_violation(text2) or not text2.strip():
                    _log.warning(f"[carousel] COMPLIANCE blocked llm device={dev.id} product={product!r} words={rep!r}")
                    return
                _log.info(f"[carousel] COMPLIANCE downgraded llm device={dev.id} product={product!r} words={rep!r}")
                text = text2
        except Exception as e:
            _log.warning(f"[carousel] LLM gen failed device={dev.id} product={product}: {e}")
            return

    # 3) 推 TTS（复用弹幕链路的推流；音色=客户自选 > 角色映射 > 服务商默认）
    voice = None
    try:
        from app.services.tts_voices import resolve_device_voice
        voice = resolve_device_voice(db, dev)
    except Exception:
        pass
    speak_status = await _push_tts_to_device(mac, text, session_id=0, ref_msg_id=0, voice=voice)

    # 4) 落库（carousel 消息 + 刷新活跃时间戳防止连环触发）
    try:
        sess = (
            db.query(LiveDialogSession)
            .filter_by(device_id=dev.id, closed_at=None)
            .order_by(LiveDialogSession.id.desc())
            .first()
        )
        if not sess:
            sess = LiveDialogSession(device_id=dev.id, customer_id=dev.customer_id,
                                     room_id=dev.live_room_id or "")
            db.add(sess)
            db.flush()
        msg = LiveDialogMessage(
            session_id=sess.id,
            msg_type="reply",
            direction="out",
            user_nick="轮播",
            content=text,
            error=None if speak_status.get("delivered") else f"tts_{speak_status.get('reason', 'fail')}",
        )
        db.add(msg)
        sess.reply_count = (sess.reply_count or 0) + 1
        sess.last_active_at = datetime.utcnow()
        dev.live_last_msg_at = datetime.utcnow()  # 关键：防止下一轮 15s 后立刻再讲
        db.commit()
        _log.info(
            f"[carousel] device={dev.id} spoke product={product!r} source={source} "
            f"delivered={speak_status.get('delivered')} chars={len(text)}"
        )
    except Exception:
        db.rollback()
        _log.exception(f"[carousel] record failed device={dev.id}")


# ============================================================
# FastAPI app
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    _log.info("[boot] barrage listener starting")
    Base.metadata.create_all(bind=engine)  # 兜底建表（生产由主服务先建好）

    # 复制主服务 main.py 的 idempotent ALTER（8888 是独立进程，
    # 启动时可能跟 8000 主服务的 ALTER 竞态，所以这里也补一遍）
    with engine.begin() as conn:
        from sqlalchemy import text
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(device)")).fetchall()]
        for col_name, col_type in [
            ("activation_code", "VARCHAR(6)"),
            ("tts_voice", "VARCHAR(128)"),
            ("live_url", "VARCHAR(256)"),
            ("live_room_id", "VARCHAR(32)"),
            ("live_mode", "VARCHAR(16) DEFAULT 'off'"),
            ("live_barrage_token", "VARCHAR(64)"),
            ("live_started_at", "DATETIME"),
            ("live_last_msg_at", "DATETIME"),
            ("live_priority", "VARCHAR(16) DEFAULT 'barrage'"),
            # ---- 2026-09-03 卖货机式暂停软开关（stage A）----
            ("live_paused", "BOOLEAN DEFAULT 0"),
            ("ai_role", "VARCHAR(32) DEFAULT '默认助手'"),
            # ---- 2026-08-29 卖货三步配置（音色设置.txt）----
            ("role_prompt_mode", "VARCHAR(16) DEFAULT 'preset'"),
            ("custom_prompt", "TEXT"),
            ("carousel_product_ids", "VARCHAR(512)"),
            ("carousel_interval", "INTEGER DEFAULT 60"),
            ("carousel_index", "INTEGER DEFAULT 0"),
            ("carousel_mode", "VARCHAR(16) DEFAULT 'cold'"),
            # ---- 2026-09-03 开播台 console：防冷场开关 ----
            ("anti_cold_enabled", "BOOLEAN DEFAULT 1"),
            # ---- 2026-09-04 开播台 console：人工唤醒开关（屏蔽外界现场声应答）----
            ("manual_wake", "BOOLEAN DEFAULT 0"),
            # ---- 2026-09-01 直播间管理：设备关联直播间（live_room.id）----
            ("room_ref_id", "INTEGER"),
            # ---- 2026-09-01 销售模式模板（功能⑥）----
            ("sales_mode", "VARCHAR(16) DEFAULT 'retail'"),
            # ---- 2026-09-06 av78 开播台本场上架商品（product_lib.id 逗号分隔）----
            ("live_product_ids", "VARCHAR(512)"),
        ]:
            if col_name not in cols:
                try:
                    conn.execute(text(f"ALTER TABLE device ADD COLUMN {col_name} {col_type}"))
                    _log.info(f"[boot] ALTER device ADD {col_name}")
                except Exception as e:
                    _log.warning(f"[boot] ALTER {col_name} skip: {e}")
        # customer.email（找回密码用）
        cust_cols = [row[1] for row in conn.execute(text("PRAGMA table_info(customer)")).fetchall()]
        if "email" not in cust_cols:
            try:
                conn.execute(text("ALTER TABLE customer ADD COLUMN email VARCHAR(120)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_email ON customer(email)"))
                _log.info("[boot] ALTER customer ADD email")
            except Exception as e:
                _log.warning(f"[boot] ALTER customer.email skip: {e}")
        # ---- 2026-09-01 功能⑨ 微信提醒：customer 3 列 + device 1 列（幂等）----
        for col_name, col_type in [
            ("pushplus_token", "VARCHAR(64)"),
            ("notify_flags", "VARCHAR(64) DEFAULT ''"),
            ("balance_alert_at", "DATETIME"),
        ]:
            if col_name not in cust_cols:
                try:
                    conn.execute(text(f"ALTER TABLE customer ADD COLUMN {col_name} {col_type}"))
                    _log.info(f"[boot] ALTER customer ADD {col_name} (wechat notify)")
                except Exception as e:
                    _log.warning(f"[boot] ALTER customer.{col_name} skip: {e}")
        if "stream_alert_at" not in cols:
            try:
                conn.execute(text("ALTER TABLE device ADD COLUMN stream_alert_at DATETIME"))
                _log.info("[boot] ALTER device ADD stream_alert_at (wechat notify)")
            except Exception as e:
                _log.warning(f"[boot] ALTER device.stream_alert_at skip: {e}")
        # ---- 2026-09-04 需求22 算力码（订阅天数卡）：customer 加 2 列（幂等）----
        for col_name, col_type in [
            ("compute_expires_at", "DATETIME"),
            ("compute_activated_at", "DATETIME"),
        ]:
            if col_name not in cust_cols:
                try:
                    conn.execute(text(f"ALTER TABLE customer ADD COLUMN {col_name} {col_type}"))
                    _log.info(f"[boot] ALTER customer ADD {col_name} (compute code)")
                except Exception as e:
                    _log.warning(f"[boot] ALTER customer.{col_name} skip: {e}")
        # ---- 2026-09-07 av80 carousel 逐条播：script_item 加 type（fixed/generated，幂等）----
        try:
            si_cols = [row[1] for row in conn.execute(text("PRAGMA table_info(script_item)")).fetchall()]
            if si_cols and "type" not in si_cols:
                conn.execute(text("ALTER TABLE script_item ADD COLUMN type VARCHAR(16) DEFAULT 'fixed'"))
                _log.info("[boot] ALTER script_item ADD type (carousel per-line)")
        except Exception as e:
            _log.warning(f"[boot] ALTER script_item.type skip: {e}")
        # ---- 2026-09-07 AI 角色页下线：删除 device.persona_id / rule_ids 死列（幂等 DROP）----
        # SQLite <3.35 不支持 DROP COLUMN 时被内层 except 捕获（死列无害，无人再读写）
        try:
            cur_cols = [row[1] for row in conn.execute(text("PRAGMA table_info(device)")).fetchall()]
            for drop_col in ("persona_id", "rule_ids"):
                if drop_col in cur_cols:
                    try:
                        conn.execute(text(f"ALTER TABLE device DROP COLUMN {drop_col}"))
                        _log.info(f"[boot] ALTER device DROP COLUMN {drop_col}")
                    except Exception as e:
                        _log.warning(f"[boot] device DROP COLUMN {drop_col} unsupported/skipped: {e}")
        except Exception as e:
            _log.warning(f"[boot] device DROP COLUMN probe skip: {e}")
        # ---- 2026-09-11 av96-3 商家刷屏过滤：speech_config 加 flood_filter_names（幂等）----
        # 两条服务共用一份 SQLite，8000/8888 都要能独立跑完迁移（谁先起谁建列）。
        try:
            sc_cols5 = [row[1] for row in conn.execute(text("PRAGMA table_info(speech_config)")).fetchall()]
            if sc_cols5 and "flood_filter_names" not in sc_cols5:
                conn.execute(text("ALTER TABLE speech_config ADD COLUMN flood_filter_names TEXT"))
                _log.info("[boot] ALTER speech_config ADD flood_filter_names (av96-3 flood filter)")
        except Exception as e:
            _log.warning(f"[boot] ALTER speech_config.flood_filter_names skip: {e}")

        # ---- 需求28/29（2026-09-16）：announcement 表 + 每日限时两列（幂等）----
        # ⚠️ director_loop 跑在 8888，运行中"到点停播"要靠这两列；8000 侧调同一个共享函数。
        #    实现只有一份 = app/schema_migrations.py，杜绝"改了一处忘了另一处"。
        try:
            from app.schema_migrations import ensure_req28_29, ensure_profit
            _mig = ensure_req28_29(conn, _log)
            _mig_profit = ensure_profit(conn, _log)
            if any(_mig.values()) or any(_mig_profit.values()):
                _log.info(f"[boot] req28/29+profit migration applied: {_mig} {_mig_profit}")
        except Exception as e:
            _log.warning(f"[boot] req28/29 migration skip: {e}")

    # 不在 lifespan 调 reload_rooms()，避免与主服务 8000 ALTER 竞态
    # 首次 WS 连接时再调 reload_rooms()（见 barrage_ws 入口）
    _log.info(f"[boot] routes will lazy-load on first WS connection")

    # 启动云端 collector（2026-08-27 新增）：自动连抖音直播间抓弹幕
    try:
        from app.services.cloud_collector import install_into_lifespan
        install_into_lifespan(asyncio.get_event_loop())
    except Exception as e:
        _log.exception(f"[boot] cloud_collector install failed: {e}")

    # 启动无弹幕轮播调度器（2026-08-29 新增）：冷场时自动讲产品
    carousel_task = asyncio.create_task(carousel_loop())

    # 启动导播执行器（2026-09-03 新增）：让 direct_plan_json 的定时逼单/随机报时/防冷场在运行时生效
    director_task = None
    try:
        from app.services.director import director_loop
        director_task = asyncio.create_task(director_loop())
        _log.info("[boot] director_loop scheduled")
    except Exception as e:
        _log.exception(f"[boot] director_loop start failed: {e}")

    yield

    # 停轮播调度器
    carousel_task.cancel()
    try:
        await carousel_task
    except (asyncio.CancelledError, Exception):
        pass
    # 停导播执行器
    if director_task:
        director_task.cancel()
        try:
            await director_task
        except (asyncio.CancelledError, Exception):
            pass

    # 关停所有 collector
    try:
        from app.services.cloud_collector import shutdown_all
        shutdown_all()
    except Exception as e:
        _log.warning(f"[shutdown] cloud_collector stop failed: {e}")
    _log.info("[shutdown] barrage listener bye")


app = FastAPI(title="AI-Seller Barrage Listener", lifespan=lifespan)


@app.get("/health")
async def health():
    """健康检查（供主服务 / 运维 curl）"""
    return {
        "ok": True,
        "ts": datetime.utcnow().isoformat() + "Z",
        "active_rooms": len(_room_to_device),
    }


@app.get("/current-room")
async def current_room(token: str = ""):
    """av64f2：跟随采集器探测"设备当前值守房间"的轻量 HTTP 口。

    旧做法：capture_follow 每 15s 开一条临时 WS auth 拿 room_id 再关
    → 云端日志每 15s 一条 "auth ok→disconnected" 假断连，排障干扰大。
    改走本接口后不再有 WS 抖动。token 错误统一返回 404 语义（不泄露存在性）。
    """
    if not token:
        return {"ok": False, "error": "missing_token"}
    db = SessionLocal()
    try:
        dev = db.query(Device).filter_by(live_barrage_token=token).first()
        # ★ av107：直播间可选。未开播仍返回 None（本机跟随器据此走本地兜底房号）；
        #   开播但未绑房时也返回 None，避免把空串当房号下发。
        if not dev or dev.live_mode != "auto" or not dev.live_room_id:
            return {"ok": True, "room_id": None}
        return {"ok": True, "room_id": dev.live_room_id, "device_id": dev.id}
    finally:
        db.close()


@app.websocket("/ws")
async def barrage_ws(ws: WebSocket):
    """DouyinBarrageGrab 推过来的弹幕

    协议：
      客户端连接时第一帧必须是 auth：{"action":"auth","token":"<device.live_barrage_token>"}
      验证通过后，推弹幕：{"type":"ChatMessage","data":{"roomId":"...","content":"...","nickname":"...","userId":"..."}}
      服务端回 ack：{"ack":true,"id":<id>}（避免客户端堆积）
    """
    await ws.accept()
    token: str | None = None
    db = SessionLocal()
    try:
        # ---- 1) 鉴权 ----
        auth_raw = await ws.receive_text()
        try:
            auth_msg = json.loads(auth_raw)
            token = (auth_msg.get("token") or "").strip()
        except Exception:
            await ws.send_json({"ack": False, "error": "invalid auth json"})
            await ws.close()
            return
        if not token:
            await ws.send_json({"ack": False, "error": "missing token"})
            await ws.close()
            return
        dev: Device | None = db.query(Device).filter_by(live_barrage_token=token).first()
        if not dev:
            await ws.send_json({"ack": False, "error": "token not found"})
            await ws.close()
            return
        # ★ av107：直播间降级为「可选记忆」——不再强制 dev.live_room_id 非空。
        #   只要求设备处于开播态（live_mode=auto）。未绑房的设备由本机采集端推弹幕上来，
        #   room_id 走「客户端上报的 roomId → 设备 live_room_id」兜底，路由用 `or dev.id`
        #   （见 process_barrage）命中推送方自己的设备。旧行为（有房）完全不变。
        if dev.live_mode != "auto":
            await ws.send_json({"ack": False, "error": "device live_mode!=auto"})
            await ws.close()
            return

        # 上报房间：优先设备已绑房号，未绑时留空（由客户端每条消息自带 roomId）
        _ack_room = dev.live_room_id or ""
        await ws.send_json({"ack": True, "room_id": _ack_room, "device_id": dev.id})
        _log.info(f"[ws] auth ok: device_id={dev.id} room={_ack_room or '(未绑房)'}")

        # 内存路由表确保有这条（未绑房时无法按房号路由，靠 process_barrage 的 or dev.id 兜底）
        maybe_reload()
        if dev.live_room_id and dev.live_room_id not in _room_to_device:
            _room_to_device[dev.live_room_id] = dev.id

        # ---- 2) 接收弹幕循环 ----
        msg_id = 0
        while True:
            try:
                raw = await ws.receive_text()
            except WebSocketDisconnect:
                _log.info(f"[ws] device_id={dev.id} disconnected")
                break
            except Exception as e:
                _log.warning(f"[ws] receive error: {e}")
                break

            msg_id += 1
            try:
                obj = json.loads(raw)
            except Exception:
                await ws.send_json({"ack": False, "id": msg_id, "error": "invalid json"})
                continue

            # ---- 3) 处理消息：ChatMessage 进 AI 流程；Gift/Social(关注) 只落库展示 ----
            msg_type = obj.get("type") or obj.get("msgType") or ""
            data = obj.get("data") or obj
            # ★ av107：dev.live_room_id 可能为空 → 用 or "" 兜底，避免拼出字符串 "None"
            room_id = str(data.get("roomId") or data.get("room_id") or dev.live_room_id or "")
            user_nick = data.get("nickname") or data.get("userNick") or "匿名"
            user_id = str(data.get("userId") or data.get("user_id") or "")

            if msg_type in ("GiftMessage", "gift"):
                gift_name = (data.get("giftName") or data.get("gift_name") or "礼物").strip()
                gift_count = int(data.get("giftCount") or data.get("gift_count") or 1)
                asyncio.create_task(
                    _record_event_async(dev.id, room_id, "gift", user_nick,
                                        f"送出 {gift_name}×{gift_count}", gift_count=gift_count,
                                        user_id=user_id)
                )
                # 2026-09-03 导播：按 direct_plan 的 gift 模块播音（去抖+模板，zero LLM）
                if _director_gate(dev):
                    asyncio.create_task(
                        _director_event_fire(dev.id, "gift", nick=user_nick, uid=user_id,
                                             gift_name=gift_name, gift_count=gift_count)
                    )
                await ws.send_json({"ack": True, "id": msg_id, "type": "gift"})
                continue
            if msg_type in ("SocialMessage", "follow", "FollowMessage"):
                asyncio.create_task(
                    _record_event_async(dev.id, room_id, "follow", user_nick, "关注了直播间",
                                        user_id=user_id)
                )
                if _director_gate(dev):
                    asyncio.create_task(
                        _director_event_fire(dev.id, "follow", nick=user_nick, uid=user_id)
                    )
                await ws.send_json({"ack": True, "id": msg_id, "type": "follow"})
                continue
            if msg_type in ("MemberMessage", "enter", "roomEnter"):
                # 2026-09-03 进入欢迎：落一条 enter(in) 展示 + 按 welcome 模块欢迎（A-3）
                asyncio.create_task(
                    _record_event_async(dev.id, room_id, "enter", user_nick, "进入了直播间",
                                        user_id=user_id)
                )
                if _director_gate(dev):
                    asyncio.create_task(
                        _director_event_fire(dev.id, "enter", nick=user_nick, uid=user_id)
                    )
                await ws.send_json({"ack": True, "id": msg_id, "type": "enter"})
                continue
            if msg_type in ("LikeMessage", "like"):
                like_cnt = int(data.get("likeCount") or data.get("like_count") or data.get("count") or 1)
                asyncio.create_task(
                    _record_event_async(dev.id, room_id, "like", user_nick,
                                        f"点了 {like_cnt} 个赞", user_id=user_id)
                )
                if _director_gate(dev):
                    asyncio.create_task(
                        _director_event_fire(dev.id, "like", nick=user_nick, uid=user_id,
                                             like_cnt=like_cnt)
                    )
                await ws.send_json({"ack": True, "id": msg_id, "type": "like"})
                continue
            if msg_type not in ("ChatMessage", "chat", "danmaku"):
                await ws.send_json({"ack": True, "id": msg_id, "skipped": msg_type})
                continue

            content = (data.get("content") or "").strip()

            if not content:
                await ws.send_json({"ack": True, "id": msg_id, "skipped": "empty"})
                continue

            # ---- 4) 路由：按 room_id 找设备 ----
            target_device_id = _room_to_device.get(room_id) or dev.id

            # ---- 4.5) av96-3 商家/运营刷屏过滤 ----
            # av95 审计：账号「刷刷好物」一人 141 条（全场最多），反复刷自家规格；
            # AI 把每条都当观众提问去答，形成 273 条无意义往返，观众直接质疑「在放录屏吗」。
            # 双重判定：① 客户配置的商家昵称名单 ② 同昵称 60s 内发言 ≥8 条。
            # 命中 → 只落库展示（标注原因）不调 LLM；不静默丢弃，客户在列表里看得到。
            _flood_hit = False
            _flood_reason = ""
            _names = _flood_names(dev.customer_id) if dev.customer_id else set()
            if user_nick and user_nick in _names:
                _flood_hit, _flood_reason = True, "flood_name"
            else:
                _is_flood, _n = _is_flooding(dev.mac or "", user_nick or "")
                if _is_flood:
                    _flood_hit = True
                    _flood_reason = f"flood_repeat_x{_n}"
            if _flood_hit:
                _log.info(
                    f"[barrage] FLOOD filter device={target_device_id} nick={user_nick!r} "
                    f"reason={_flood_reason} content={content!r} → capture only, no LLM"
                )
                asyncio.create_task(
                    _record_event_async(target_device_id, room_id, "barrage", user_nick,
                                        content, user_id=user_id, note=_flood_reason)
                )
                await ws.send_json({"ack": True, "id": msg_id, "room": room_id,
                                    "skipped": _flood_reason})
                continue

            # ---- 5) 异步处理（不阻塞 ws 接收）----
            asyncio.create_task(
                process_barrage(target_device_id, room_id, user_nick, content,
                                device_mac=dev.mac, user_id=user_id)
            )
            await ws.send_json({"ack": True, "id": msg_id, "room": room_id})
    finally:
        db.close()


@app.post("/admin/reload-rooms")
async def admin_reload_rooms(request: Request):
    """管理后台手动刷新路由表（无鉴权：仅监听 127.0.0.1，由 nginx 限访问）"""
    reload_rooms()
    return {"ok": True, "rooms": _room_to_device}


@app.post("/admin/kick-sync")
async def admin_kick_sync(request: Request):
    """主服务(8000)通知：客户保存地址/开启直播助手 → 立即同步 collector（无鉴权：仅 127.0.0.1）"""
    try:
        from app.services.cloud_collector import kick_sync
        kick_sync()
    except Exception as e:
        _log.warning(f"[kick-sync] failed: {e}")
    return {"ok": True, "rooms": _room_to_device}


@app.post("/admin/open-line")
async def admin_open_line(request: Request):
    """主服务(8000)开播后通知：立即播开场话术（复刻参考站"开始导播→推开场"）。

    在 8888 导播进程内调用 director.speak_open_line —— 与 director_loop 同进程共享
    _last_timer，开场播音会刷新周期计时，防止开播后 director_loop 又补播一遍首条。
    设备离线/无话术则静默跳过（speak_open_line 内部兜底）。仅 127.0.0.1 内部调用。
    """
    data = await request.json()
    device_id = int((data or {}).get("device_id") or 0)
    opened = False
    if device_id:
        db = SessionLocal()
        try:
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev is not None:
                from app.services.director import speak_open_line
                opened = await speak_open_line(db, dev)
            db.commit()
        except Exception as e:
            db.rollback()
            _log.warning(f"[admin/open-line] device={device_id} failed: {e}")
        finally:
            db.close()
    return {"ok": True, "device_id": device_id, "opened": opened}
