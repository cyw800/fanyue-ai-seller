"""
凡越AI直播卖货机器人 —— 云端抖音弹幕采集器

架构（2026-08-27 重构）：
  这个进程跑在 8888 (barrage_listener) 同一个容器里，
  lifespan 启动时扫描 device 表中 live_mode='auto' 且 live_room_id 非空的设备，
  为每个设备开一个 daemon 线程 → DouyinLiveClient.connect(block=True)
  on_chat 回调里跨线程把弹幕推到 process_barrage (async)
  → 走完整的 LLM 回复 → 落 live_dialog_message

  取消了对「主播本地电脑」+ WebSocket 推送到 8888 的依赖，
  客户 / 主播完全不用电脑或任何本地软件。

依赖（容器内已装 requests；要补 websocket-client + Node.js + jsdom）：
  pip install websocket-client
  Dockerfile 加 Node.js + jsdom
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from app.db import SessionLocal
from app.models import Device

_log = logging.getLogger("cloud.collector")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")

# 把 client_capture/ 加进 sys.path（douyin_live / proto_wire 在那里）
_CLIENT_CAPTURE_DIR = Path(__file__).resolve().parent.parent.parent / "client_capture"
if str(_CLIENT_CAPTURE_DIR) not in sys.path:
    sys.path.insert(0, str(_CLIENT_CAPTURE_DIR))

try:
    from douyin_live import DouyinLiveClient, SignError
    _IMPORT_OK = True
except Exception as _e:
    DouyinLiveClient = None
    SignError = Exception
    _IMPORT_OK = False
    _IMPORT_ERR = _e

# 容器内强制走 which node + 全局 node_modules
# （避免 client_config.json 里的 Windows 路径在 Linux 里死掉）
if _IMPORT_OK:
    try:
        import douyin_live as _dl
        import shutil
        _linux_node = shutil.which("node") or "/usr/bin/node"
        _dl._NODE = _linux_node
        # 探测 jsdom 路径
        for cand in (
            "/usr/local/lib/node_modules",
            "/usr/lib/node_modules",
            "/usr/local/lib/node",
        ):
            if os.path.isdir(os.path.join(cand, "jsdom")):
                _dl._NODE_PATH = cand
                break
        else:
            _dl._NODE_PATH = ""
        _log.info(f"[install] force _NODE={_dl._NODE} _NODE_PATH={_dl._NODE_PATH}")
    except Exception as _e:
        _log.warning(f"[install] force node path failed: {_e}")


# ============================================================
# 全局：collector 状态
# ============================================================

# 当前正在跑的 collector 线程，key = device.id
_collectors: dict[int, threading.Thread] = {}
# 抖音 client 实例（要 stop 用）
_clients: dict[int, "DouyinLiveClient"] = {}
# 异步事件循环引用（从 8888 lifespan 注入，跨线程调 process_barrage 用）
_main_loop: asyncio.AbstractEventLoop | None = None
# 重入锁：避免同时跑 add/remove
_lock = threading.Lock()


# ============================================================
# 跨线程推送到 process_barrage
# ============================================================

def push_barrage_to_main(device_id: int, room_id: str, user_nick: str, content: str,
                         device_mac: str = ""):
    """从抖音 client 的同步 thread 调到这里 → 跨线程推到主事件循环的 process_barrage

    2026-09-26 修复（任务511，根因）：
      原先签名缺 device_mac、调用 process_barrage 时也未传，导致 process_barrage
      内 device_mac="" 恒为假 → 走 `else: device_online = False` → 每一条云端采集
      的观众弹幕都被判为「设备离线」→ 落 STEP0 capture-only，**不进 LLM、不回复**。
      实测后果：当前容器 19 条 capture-only、历史容器 8294 条，观众提问长期被静默丢弃
      （日志只记 `device=9 offline → capture-only, no LLM`，不报错，故长期未被发现）。
      此处补传 MAC；若上游仍传空，则显式 WARN，杜绝再次静默发生。
    """
    if _main_loop is None or _main_loop.is_closed():
        _log.warning("[push] main loop not ready, drop barrage")
        return
    _mac = (device_mac or "").strip().lower()
    if not _mac:
        # 空 MAC 会让 process_barrage 判定设备离线 → 弹幕被静默 capture-only。
        # 这里必须吵，不能静默（本 bug 就是静默导致拖了很久没被发现）。
        _log.warning(
            f"[push] device_mac is EMPTY for device={device_id} room={room_id} "
            f"nick={user_nick!r} → 该弹幕将被判为设备离线（capture-only，不进 LLM）。"
            f"请检查调用方是否漏传 device_mac（cloud_collector.on_chat）。"
        )
    from app.services.barrage_listener import process_barrage
    try:
        asyncio.run_coroutine_threadsafe(
            process_barrage(device_id, room_id, user_nick, content, device_mac=_mac),
            _main_loop,
        )
    except Exception as e:
        _log.exception(f"[push] schedule fail: {e}")


def _nick_from_user(user) -> str:
    """douyin_live on_chat 传的 user 可能是 dict / str，统一转字符串"""
    if user is None:
        return "匿名"
    if isinstance(user, dict):
        return user.get("nick_name") or user.get("nickname") or user.get("nickName") or "匿名"
    if isinstance(user, (bytes, bytearray)):
        try:
            return user.decode("utf-8", errors="replace") or "匿名"
        except Exception:
            return "匿名"
    s = str(user).strip()
    return s or "匿名"


# ============================================================
# 单个设备的 collector 线程
# ============================================================

def _device_collector_loop(device_id: int, live_room_id: str, cookie: str = ""):
    """单设备的长连线程：拉弹幕 → push_barrage_to_main"""
    _log.info(f"[collector-{device_id}] start, room={live_room_id}")
    backoff = 2
    while True:
        client: DouyinLiveClient | None = None
        try:
            # 设备可能已被解绑 → 退出
            db = SessionLocal()
            try:
                dev = db.query(Device).filter_by(id=device_id).first()
            finally:
                db.close()
            if not dev or dev.live_mode != "auto" or not dev.live_room_id:
                _log.info(f"[collector-{device_id}] device unbound or live_mode!=auto, stop")
                return
            if dev.live_room_id != live_room_id:
                live_room_id = dev.live_room_id
                _log.info(f"[collector-{device_id}] room_id changed → {live_room_id}")

            # 2026-09-26 修复（任务511，根因）：MAC 在此处取出并显式捕获进闭包，
            # 否则 on_chat 推给 process_barrage 的 device_mac 为空 → 弹幕恒被判离线。
            _dev_mac = (dev.mac or "").strip().lower()
            if not _dev_mac:
                _log.warning(
                    f"[collector-{device_id}] device.mac is EMPTY → 该设备所有弹幕将被判为"
                    f"设备离线（capture-only，不进 LLM）。请在设备页补齐 MAC。"
                )

            def on_chat(user, content, _mac=_dev_mac):
                # user 可能是 dict（douyin parse_chat_message 输出），统一转字符串
                nick = _nick_from_user(user)
                _log.info(f"[collector-{device_id}] on_chat: user={nick!r} content={content!r}")
                push_barrage_to_main(device_id, live_room_id, nick, content, device_mac=_mac)

            client = DouyinLiveClient(
                live_id=live_room_id,
                callbacks={"on_chat": on_chat},
                cookie=cookie,
            )
            _clients[device_id] = client
            client.connect(block=True)
            # 正常返回：被 stop() 调了
            _log.info(f"[collector-{device_id}] client stopped (clean)")
            return
        except SignError as e:
            _log.warning(f"[collector-{device_id}] sign error: {e}, retry in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        except Exception as e:
            _log.exception(f"[collector-{device_id}] crashed: {e}, retry in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        finally:
            if client is not None:
                try:
                    client.stop()
                except Exception:
                    pass
            _clients.pop(device_id, None)


# ============================================================
# 启动 / 停止 / 重扫
# ============================================================

def start_collector_for_device(device_id: int, live_room_id: str, cookie: str = ""):
    """为单个设备启动 collector 线程（幂等：已存在则跳过）"""
    with _lock:
        if device_id in _collectors and _collectors[device_id].is_alive():
            _log.info(f"[collector-{device_id}] already running, skip")
            return
        t = threading.Thread(
            target=_device_collector_loop,
            args=(device_id, live_room_id, cookie),
            daemon=True,
            name=f"collector-{device_id}",
        )
        _collectors[device_id] = t
        t.start()
        _log.info(f"[collector-{device_id}] thread started")


def stop_collector_for_device(device_id: int):
    """停掉某设备的 collector（解绑时调用）"""
    with _lock:
        c = _clients.pop(device_id, None)
        if c is not None:
            try:
                c.stop()
            except Exception:
                pass
        t = _collectors.pop(device_id, None)
    if t is not None:
        _log.info(f"[collector-{device_id}] marked stopped")


def scan_and_sync():
    """扫描 DB，把 live_mode=auto 且未在跑的设备拉起来；已解绑的设备停掉。

    被 lifespan 周期调用（默认 15 秒一次）；
    客户保存地址/开启直播助手时也会即时调用（_kick_sync，跨进程安全）。
    """
    if not _IMPORT_OK:
        _log.warning(f"[scan] import douyin_live failed earlier: {_IMPORT_ERR}, skip scan")
        return
    db = SessionLocal()
    try:
        try:
            rows = db.query(Device).filter(
                Device.live_mode == "auto",
                Device.live_room_id.isnot(None),
                Device.customer_id.isnot(None),
            ).all()
        except Exception as e:
            _log.warning(f"[scan] DB not ready: {e}")
            db.rollback()
            return
        active_ids = {d.id for d in rows}
    finally:
        db.close()

    # 1) 新增 / 已存在但 dead 的 → 拉起
    for d in rows:
        if d.id not in _collectors or not _collectors[d.id].is_alive():
            cookie = ""  # TODO: 后续从 device 表读 cookie
            start_collector_for_device(d.id, d.live_room_id, cookie)

    # 2) DB 里消失的 → 停掉
    with _lock:
        dead = [did for did in _collectors if did not in active_ids]
    for did in dead:
        stop_collector_for_device(did)


# ============================================================
# 接入 barrage_listener lifespan
# ============================================================

def install_into_lifespan(main_loop: asyncio.AbstractEventLoop):
    """被 barrage_listener lifespan 调一次：注入 event loop + 启动后台扫描任务"""
    global _main_loop
    _main_loop = main_loop
    _log.info(f"[install] main loop injected: {main_loop}")
    if not _IMPORT_OK:
        _log.warning(f"[install] douyin_live not importable: {_IMPORT_ERR}")
        return
    # 起 1 个后台 task 跑周期扫描
    asyncio.create_task(_scan_periodically())


async def _scan_periodically():
    """每 15 秒扫一次 DB，新增/移除 collector（原 60s：客户开直播间要等 1 分钟，太久）"""
    while True:
        try:
            scan_and_sync()
        except Exception as e:
            _log.exception(f"[scan-periodic] error: {e}")
        await asyncio.sleep(15)


def shutdown_all():
    """关停所有 collector（容器关闭时调）"""
    for did in list(_collectors.keys()):
        stop_collector_for_device(did)
    _log.info("[shutdown] all collectors stopped")


def kick_sync():
    """客户保存地址/开启直播助手后立即同步采集器（8888 进程内调用）。

    8000 主进程通过 HTTP /admin/kick-sync 触发本函数，让新直播间
    马上开始采集，而不是等最多 15 秒的周期扫描。
    """
    try:
        scan_and_sync()
    except Exception as e:
        _log.warning(f"[kick] sync failed: {e}")
