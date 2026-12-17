"""
独立常驻控制通道（av64j）— 复刻参考站③卖货控制通道的免人工唤醒信令。

背景
----
xiaozhi 固件主语音 WS 是"按需建连"（idle 不连、断线不自动重连），所以设备插上后主 WS
不连 → 开播台显示"离线"，必须人工点导播唤醒。控制通道是一条设备开机即连、断线自动重连、
**独立于语音流**的常驻 WS，只承载服务端→设备的轻量指令（start/stop）。设备收到 start
后在固件侧拉起主语音 WS（自动进入开播），从而真正免人工唤醒。

设计
----
- 每台设备控制 WS 是设备自己主动连的（开机即连），服务端被动 accept。
- 这里只维护"哪些设备的控制通道在线"，以及向它们下发指令的能力。
- 它和主语音 WS 的 device_manager 是**两个独立维度**：
    control_channel 在线  = 设备物理在线、可被唤醒
    device_manager 在线   = 设备正在语音交互/直播口播
- 同 mac 只允许一条控制 WS（重复连踢旧），由本模块 register 保证。

av108：在线判定分两个口径
--------------------------
- is_online(mac)         严格口径：此刻 WS == CONNECTED。用于发指令（send_command）。
- is_online_grace(mac)   宽限口径：严格在线 或 距上次见到设备 ≤ CONTROL_GRACE_S。
                         仅用于后台展示（client.py 的 `_device_is_online`）。
控制通道自身重连有最长约 45s 的空窗，空窗内两条通道同时不在线会让页面闪现
"设备离线"。宽限口径把这个空窗盖住，页面稳定显示"待机·上线自动开场"。

指令协议（服务端 → 设备，文本 JSON）：
    {"type": "control", "command": "start"}   # 拉起主语音 WS，进入开播
    {"type": "control", "command": "stop"}    # 若在说/听则关语音，回到 idle

av112：`start` 必须受 live_mode 闸门
------------------------------------
`start` 会让设备开麦说话，属于"对外发声"的动作，**只能由客户明确开播触发**。
故 `WakeCoordinator.wake()` 增加 `live_mode == "auto"` 检查（详见该方法注释）：
关播状态下不再唤醒，杜绝"停播后设备每次上电仍自动出声"。
开播动作侧（client.py 两条开播路径）已同步补齐"开播即补一次唤醒"。
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import WebSocket
from starlette.websockets import WebSocketState

_log = logging.getLogger("ai_seller.control_channel")

# av108：控制通道"最近见过"宽限期（秒）。仅用于后台在线展示，不用于发指令。
# 依据：控制通道自身重连空窗实测最长 45s（2026-09-16 16:16:51 断 → 16:17:36 回），
# 取 90s = 2 倍实测余量。⇒ 空窗内后台仍显示"待机·上线自动开场"而非"设备离线"。
CONTROL_GRACE_S = 90.0


@dataclass
class ControlConn:
    """一台设备当前唯一的控制通道连接。

    注：av108 的"最近见过"时间**不放这里**，而是放在 manager 的 `_last_seen_at`
    里 —— 因为连接会被 unregister/cleanup pop 掉，而宽限期要在 pop 之后仍有效。
    """
    mac: str
    websocket: WebSocket
    connected_at: datetime = field(default_factory=datetime.utcnow)
    is_alive: bool = True


class ControlChannelManager:
    """设备控制通道注册表（独立于主语音 device_manager）。"""

    def __init__(self):
        self._conns: dict[str, ControlConn] = {}
        # av108：独立于 _conns 的"最近见过"记忆（mac -> 单调秒）。
        # ⚠️ 必须独立于 _conns：unregister/cleanup 会把连接 pop 掉，
        #    而宽限期恰恰是在"连接刚断"之后才起作用 —— 记忆不能跟着连接一起消失。
        # 只保留最后一个时间戳，条目数 = 历史出现过的 mac 数（量级极小，无需清理）。
        self._last_seen_at: dict[str, float] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _now() -> float:
        """单调时钟（秒）。用 loop.time() 而非 time.time()：不受系统时钟调整影响。

        无事件循环时（单测/脚本）退回 time.monotonic()。
        """
        try:
            return asyncio.get_event_loop().time()
        except Exception:
            import time as _t
            return _t.monotonic()

    def __len__(self) -> int:
        return len(self._conns)

    def keys(self) -> list[str]:
        return list(self._conns.keys())

    def get(self, mac: str) -> ControlConn | None:
        return self._conns.get((mac or "").lower())

    def is_online(self, mac: str) -> bool:
        """控制通道是否在线（严格口径：此刻 WS 处于 CONNECTED）。"""
        conn = self._conns.get((mac or "").lower())
        return bool(conn and conn.websocket.client_state == WebSocketState.CONNECTED)

    def touch(self, mac: str) -> None:
        """刷新"最近见过"时刻（register / 收到任何帧 / 健康探测时调用）。"""
        mac = (mac or "").lower()
        if mac:
            self._last_seen_at[mac] = self._now()

    def seconds_since_seen(self, mac: str) -> float | None:
        """距最后一次见到设备的秒数；从未见过返回 None。

        读的是独立记忆（不受 unregister 影响），故设备断开后仍能给出读数。
        """
        ts = self._last_seen_at.get((mac or "").lower())
        if not ts:
            return None
        return max(0.0, self._now() - ts)

    def is_online_grace(self, mac: str, grace_s: float = CONTROL_GRACE_S) -> bool:
        """"设备此刻是否可视为在线"——供后台展示用（宽限口径）。

        av108 背景：设备主语音 WS 是"按需建连"（连→播→固件主动断），断连后后台
        只剩控制通道一条判据；但控制通道自身也会重连，实测最长有一次 45s 空窗
        （2026-09-16 16:16:51.883 断 → 16:17:36.816 回）。空窗内两条通道同时不在线
        → 后台闪现"设备离线"，用户以为设备掉线了。

        故展示口径 = 严格在线 **或** 距上次见到设备不超过 grace_s。
        宽限期只用于"显示在线"，不用于发指令：send_command 仍走严格 CONNECTED，
        避免向已掉线的连接写数据（向死连接写会抛异常或静默丢失）。
        """
        if self.is_online(mac):
            return True
        age = self.seconds_since_seen(mac)
        if age is None:
            return False
        return age <= max(0.0, grace_s)

    async def register(self, mac: str, websocket: WebSocket) -> ControlConn:
        mac = mac.lower()
        self.touch(mac)
        conn = ControlConn(mac=mac, websocket=websocket)
        async with self._lock:
            old = self._conns.get(mac)
            if old is not None:
                # 同 mac 重复连接：踢旧，保留新
                try:
                    if old.websocket.client_state != WebSocketState.DISCONNECTED:
                        await old.websocket.close(code=1008, reason="replaced by new control conn")
                except Exception as e:
                    _log.debug("register: close old control ws failed mac=%s err=%s", mac, e)
                old.is_alive = False
                _log.info("register: replaced old control conn mac=%s", mac)
            self._conns[mac] = conn
            _log.info("register control conn mac=%s (total=%d)", mac, len(self._conns))
        return conn

    async def unregister(self, mac: str) -> ControlConn | None:
        mac = mac.lower()
        async with self._lock:
            conn = self._conns.pop(mac, None)
            if conn is not None:
                conn.is_alive = False
                _log.info("unregister control conn mac=%s (total=%d)", mac, len(self._conns))
            return conn

    async def cleanup_disconnected(self) -> list[str]:
        """摘掉已断开的连接。

        av108：pop 掉连接不影响宽限期 —— "最近见过"记忆存在独立的
        `_last_seen_at` 里，恰好要在断开后继续有效。
        """
        cleaned: list[str] = []
        async with self._lock:
            for mac, conn in list(self._conns.items()):
                if conn.websocket.client_state == WebSocketState.DISCONNECTED:
                    conn.is_alive = False
                    self._conns.pop(mac, None)
                    cleaned.append(mac)
                    _log.info("cleanup control conn mac=%s (total=%d)", mac, len(self._conns))
        return cleaned

    async def send_command(self, mac: str, command: str) -> bool:
        """向设备控制通道下发指令。设备控制通道在线且发送成功返回 True。"""
        mac = mac.lower()
        conn = self._conns.get(mac)
        if conn is None:
            _log.info("send_command: mac=%s no control conn (offline/not started)", mac)
            return False
        try:
            if conn.websocket.client_state != WebSocketState.CONNECTED:
                _log.info("send_command: mac=%s control conn not CONNECTED", mac)
                return False
            await conn.websocket.send_json({"type": "control", "command": command})
            _log.info("send_command: mac=%s <- command=%s", mac, command)
            return True
        except Exception as e:
            _log.warning("send_command: mac=%s command=%s send failed err=%s", mac, command, e)
            return False


# ============================================================
# av93：免人工唤醒（开机自动拉起主语音 WS）+ 断线自动补拉
# ------------------------------------------------------------
# 背景（av92 定位结论）：固件主语音 WS 只在三处建连——
#   ① 按键/唤醒词（ToggleChatState / StartListening 的 idle 分支）
#   ② 控制通道下发 {"type":"control","command":"start"}
#   ③ application.cc L630
# 开机流程只走到 `STATE: idle` + 连上控制通道，**主语音 WS 不会自动建**。
# 于是服务器 device_manager 里没有这台设备 → /internal/speak 恒返回
# device_offline → 不再推话术 → 设备端"一直聆听中、不播报、屏幕无字"（av92 故障）。
# 修复：控制通道一连上就由服务端主动发 start 拉起主语音 WS；
#       再由看门狗兜底，发现"物理在线但主语音 WS 掉了"就补发 start。
# ============================================================

# 两次唤醒间最小间隔（防抖：避免与 broadcast_start 重复发送）
_WAKE_MIN_INTERVAL_S = 8.0


def device_live_mode(mac: str) -> str:
    """读设备当前直播态（`auto` / `off`）。**任何异常一律返回 `"off"`**。

    av112 关键判据：唤醒是"让设备开麦说话"的动作，只有客户明确点了开播
    （`live_mode == "auto"`）才允许。查库失败时**保守取 off**——即"失败一律不唤醒"，
    理由：
      · 误唤醒的代价 = 客户没开播却听到 AI 出声（当前正在报的故障，客户直接投诉）；
      · 漏唤醒的代价 = 设备安静待在待机（可被下一次看门狗/开播动作补上，且客户看得见）。
      两者不对称，故宁可漏、不可误。
    （对照：`xiaozhi_compat._live_broadcast_state` 的读库失败是**放行**，那是播音链路，
      语义是"别把正在说的话掐了"；唤醒链路语义相反，故口径也不同。）
    """
    mac = (mac or "").lower()
    if not mac:
        return "off"
    try:
        from app.db import SessionLocal
        from app.models import Device

        db = SessionLocal()
        try:
            row = db.query(Device.live_mode).filter(Device.mac == mac).first()
        finally:
            db.close()
        if not row:
            return "off"
        val = row[0]
        return str(val) if val else "off"
    except Exception as e:
        _log.warning("device_live_mode: mac=%s read failed (%s) -> 保守取 off，不唤醒", mac, e)
        return "off"


class WakeCoordinator:
    """协调"什么时候该给设备发 start"——去重 + 看门狗。

    - note_woken(mac)：记录刚唤醒过，短时间内的重复请求直接跳过
    - wake(mac, reason)：**设备处于开播态**且主语音 WS 不在线且控制通道在线 → 发 start
    - watch_loop()：后台常驻，每 30s 巡检一遍所有控制通道在线设备
    """

    def __init__(self):
        self._last_wake: dict[str, float] = {}
        self._task = None
        # av112：被闸门拦下的次数（打日志限频用）
        self._blocked_log_at: dict[str, float] = {}

    def _now(self) -> float:
        return asyncio.get_event_loop().time()

    def note_woken(self, mac: str) -> None:
        self._last_wake[(mac or "").lower()] = self._now()

    def should_wake(self, mac: str) -> bool:
        mac = (mac or "").lower()
        last = self._last_wake.get(mac)
        if last is None:
            return True
        return (self._now() - last) >= _WAKE_MIN_INTERVAL_S

    def _log_blocked(self, mac: str, reason: str) -> None:
        """同一台设备 60s 内只记一条，避免看门狗每 30s 刷屏。"""
        now = self._now()
        if now - self._blocked_log_at.get(mac, 0.0) < 60.0:
            return
        self._blocked_log_at[mac] = now
        _log.info("wake skipped: mac=%s not live (reason=%s)", mac, reason)

    async def wake(self, mac: str, reason: str = "") -> bool:
        """发 start 拉起设备主语音 WS。带去重，返回是否真的发了。

        av112：**加 live_mode 闸门**——见下方注释，这是"关播后仍出声"的根因修复点。
        """
        from app.services.device_manager import device_manager as _dm

        mac = (mac or "").lower()
        if not mac:
            return False
        if _dm.get(mac) is not None:
            return False  # 主语音 WS 已在线，无需唤醒

        # ★ av112：关播（live_mode != "auto"）时**绝不唤醒**。
        # ------------------------------------------------------------
        # 故障现象：客户停掉直播后，设备每次上电都会自动开麦出声，怎么关都关不掉。
        # 根因：本函数原只看"主 WS 不在线 + 控制通道在线"就发 start，而
        #       device_manager 里的主 WS 在关播后本来就该是不在线的
        #       → 条件恒成立 → 每次控制通道一连上（上电/重连）必发 start
        #       → 设备 STATE: listening 开麦 → 拾现场声 → LLM → TTS 出声；
        #       下播时 device_mute_and_dark() 只是「掐断当前那句 + 熄屏」，
        #       **并不阻止下一次 start 把麦重新打开**。
        #       叠加 30s 看门狗巡检 → 形成"每 30 秒醒一次"的死循环。
        # 判据位置：speak 闸门（director.speak L93）、麦克风静音闸门（L666）、
        #       逐句打断闸门（L1204）三处都有 live_mode 检查，**唯独唤醒这里漏了**。
        #       本处补上，使"发 start"与另外三处口径一致。
        # ⚠️ 连带改动：开播动作必须自己补一次唤醒，否则会变成"开播不出声"的新故障。
        #       两条开播路径已同步补齐，见 routers/client.py：
        #         /broadcast/start 与 /speech-config/start-live 的 was_off 分支
        #         （原逻辑只在"主 WS 离线"时补，现改为开播态下无条件补一次）。
        lmode = device_live_mode(mac)
        if lmode != "auto":
            self._log_blocked(mac, reason)
            return False

        if not control_channel.is_online(mac):
            return False
        if not self.should_wake(mac):
            return False
        ok = await control_channel.send_command(mac, "start")
        if ok:
            self.note_woken(mac)
            _log.info("wake: mac=%s sent start (reason=%s)", mac, reason)
        return ok

    async def _watch_once(self) -> None:
        from app.services.device_manager import device_manager as _dm

        for mac in list(control_channel.keys()):
            try:
                if not control_channel.is_online(mac):
                    continue
                if _dm.get(mac) is not None:
                    continue  # 主语音 WS 在线，正常
                await self.wake(mac, reason="watchdog")
            except Exception as e:
                _log.warning("watchdog: mac=%s err=%s", mac, e)

    async def watch_loop(self, interval_s: int = 30) -> None:
        _log.info("wake watchdog started (interval=%ds)", interval_s)
        while True:
            try:
                await asyncio.sleep(interval_s)
                await self._watch_once()
            except asyncio.CancelledError:
                _log.info("wake watchdog cancelled")
                return
            except Exception as e:
                _log.warning("wake watchdog loop err=%s", e)

    def ensure_watch_task(self, interval_s: int = 30) -> None:
        """幂等起看门狗后台任务。"""
        if self._task is not None and not self._task.done():
            return
        try:
            self._task = asyncio.create_task(self.watch_loop(interval_s))
        except RuntimeError as e:
            _log.warning("ensure_watch_task: no running loop: %s", e)


# 全局单例
control_channel = ControlChannelManager()
wake_coordinator = WakeCoordinator()
