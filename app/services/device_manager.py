"""
设备注册表 — 管理 xiaozhi 设备的 WebSocket 连接。

参考 AI-XiaoPi (https://github.com/sysgiven/AI-XiaoPi) 的 core/danmaku/device_manager.py
优势：
- dataclass 替代裸 dict：字段类型明确，IDE 友好
- asyncio.Lock 保护：多 worker / 并发注册时安全
- 显式生命周期：register / unregister / cleanup 三段
- 内置心跳超时检测：注册后 N 秒没收到 hello 视为异常，自动踢出
"""
import asyncio
import logging
import time as _time
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

from fastapi import WebSocket
from starlette.websockets import WebSocketState

_log = logging.getLogger("ai_seller.device_manager")


@dataclass
class DeviceInfo:
    """单台设备的运行时信息。"""
    device_id: int               # Device.id（数据库主键）
    mac: str                     # 规范化小写 mac
    customer_id: int             # 绑定客户 id
    client_id: str               # 设备端 UUID
    websocket: WebSocket
    rate_controller: object      # AudioRateController（类型由调用方注入，避免循环 import）
    connected_at: datetime = field(default_factory=datetime.utcnow)
    last_seen_at: datetime = field(default_factory=datetime.utcnow)
    is_alive: bool = True
    # 口播态追踪（2026-09-03 开播台"直播中/待机"细分）：
    # last_speak_until  = 服务端判定"正在口播"的截止时刻（epoch 秒，0=从未播过）。
    #   在播音 worker 把本条 TTS 帧全部推给设备后打点，覆盖到设备端实际播完 + 尾音余量。
    # speaking() 用来给开播台区分"直播中(正在口播)" vs "开播中(待机等弹幕)"。
    last_speak_until: float = 0.0
    # 播音串行化（2026-09-04 av64s 语音断续修复，最终方案）：
    # 同一台设备同一时刻只允许一条播音链在跑（合成→灌帧→等本条真正播完→发 tts stop），
    # 保证"旧的一段必须说完，新的才接上"，不掐断、不叠音、不乱序。
    #
    # 用"每设备任务队列 + 后台播音 worker"而非阻塞锁：/internal/speak 只把一段话投进
    # speak_jobs 就立即返回（delivered=true），由常驻的 speak_worker 逐条串行播放。
    # —— 不阻塞 8888 弹幕(process_barrage 持 _device_locks 全程 await)/导演循环/事件风暴，
    #    也不触发 boss-say(30s)/push_tts(90s) 的 HTTP 超时。
    # 并发来源(导演定时+弹幕+点赞/关注/礼物事件)同时 POST /internal/speak 时，
    # 旧话术仍在播、新任务只排队不插队；真正播出在 worker 里 1 条 1 条来。
    #
    # 生命周期：worker 随设备 WS 注册后启动(asyncio.create_task(_speak_worker))，
    #          WS 断开时在 finally 里 cancel；设备离线时 worker 轮询到任务会直接跳过。
    speak_jobs: "asyncio.Queue" = field(default_factory=asyncio.Queue)
    speak_worker: object = None  # asyncio.Task；None=尚未启动或已随连接取消


class DeviceManager:
    """xiaozhi 设备 WebSocket 注册表。

    用法：
        manager = DeviceManager()
        await manager.register(DeviceInfo(...))   # 同 mac 已有连接会先踢掉旧的
        info = manager.get(mac)
        await manager.unregister(mac)
        await manager.cleanup_disconnected()       # 60s 周期跑
    """

    def __init__(self, hello_timeout_seconds: int = 30):
        self._devices: dict[str, DeviceInfo] = {}
        self._lock = asyncio.Lock()
        # hello 超时：注册后 N 秒还没收到 hello 文本帧 → 视为异常连接，自动踢
        # 默认 30s 是给小智固件 boot 后 ws+hello 留足时间（实测 < 5s，但留 buffer）
        self._hello_timeout = hello_timeout_seconds

    def __len__(self) -> int:
        return len(self._devices)

    def keys(self) -> list[str]:
        return list(self._devices.keys())

    def get(self, mac: str) -> Optional[DeviceInfo]:
        return self._devices.get(mac.lower())

    def list(self) -> list[DeviceInfo]:
        return list(self._devices.values())

    async def register(self, info: DeviceInfo) -> None:
        """注册一台设备。同 mac 已有连接会先踢掉旧连接（保留昨天修的 Bug 3 行为）。"""
        mac = info.mac.lower()
        async with self._lock:
            old = self._devices.get(mac)
            if old is not None:
                # 踢旧：先 close 旧 ws，强制它进入 DISCONNECTED，让对端尽快收 FIN
                try:
                    if old.websocket.client_state != WebSocketState.DISCONNECTED:
                        await old.websocket.close(
                            code=1008,
                            reason="replaced by new connection",
                        )
                except Exception as e:
                    _log.debug("register: close old ws failed mac=%s err=%s", mac, e)
                old.is_alive = False
                _log.info(
                    "register: replaced old connection mac=%s old_client_id=%s new_client_id=%s",
                    mac, old.client_id, info.client_id,
                )
            self._devices[mac] = info
            _log.info("register: mac=%s customer_id=%s (total=%d)", mac, info.customer_id, len(self._devices))

    async def unregister(self, mac: str) -> Optional[DeviceInfo]:
        """反注册一台设备。返回被移除的 DeviceInfo（如果存在）。"""
        mac = mac.lower()
        async with self._lock:
            info = self._devices.pop(mac, None)
            if info is not None:
                info.is_alive = False
                _log.info("unregister: mac=%s (total=%d)", mac, len(self._devices))
            return info

    async def cleanup_disconnected(self) -> List[str]:
        """清理已断开的设备。

        2026-08-27 简化：只清理 WebSocketState.DISCONNECTED 的设备。
        原来有"hello_timeout=30s 没收到 hello 帧就踢"逻辑，但小智 2.0.2 固件
        boot 后只发一次 hello，listening 状态不发任何文本帧，导致误踢。
        WS 存活由 uvicorn ping_interval=20s / ping_timeout=10s 兜底。
        """
        cleaned: list[str] = []
        async with self._lock:
            for mac, info in list(self._devices.items()):
                if info.websocket.client_state == WebSocketState.DISCONNECTED:
                    info.is_alive = False
                    self._devices.pop(mac, None)
                    cleaned.append(mac)
                    _log.info("cleanup: removed mac=%s reason=ws_disconnected (total=%d)",
                              mac, len(self._devices))
        return cleaned

    def mark_seen(self, mac: str) -> None:
        """设备发来任何消息时调用，重置 hello 超时计时。"""
        info = self._devices.get(mac.lower())
        if info is not None:
            info.last_seen_at = datetime.utcnow()

    def mark_speak_until(self, mac: str, until_epoch: float) -> None:
        """记录设备"正在口播"持续到某时刻（epoch 秒）。由 internal/speak 播完帧后调用。"""
        info = self._devices.get(mac.lower())
        if info is not None and until_epoch > info.last_speak_until:
            info.last_speak_until = until_epoch

    def speaking(self, mac: str) -> bool:
        """该设备此刻是否正在口播（内存 registry 里 last_speak_until 未过期）。"""
        info = self._devices.get(mac.lower())
        return bool(info and info.last_speak_until and _time.time() < info.last_speak_until)

    async def disconnect_device(self, mac: str, reason: str = "live_stop") -> bool:
        """服务端主动踢掉一台设备的 WebSocket 连接（下播/停止导播用）。

        对应参考站"停止导播 = 服务端关流"：close 后设备端 xiaozhi 收到 FIN，
        会自动落回 idle 状态机 + 关闭音频输出(静音) + WiFi 省电 —— 即"停即静音"。

        关闭是异步的：websocket.close() 之后 WS 接收循环会抛 WebSocketDisconnect，
        最终由该连接自己的 finally 块 unregister 本连接，无需在这里手动 pop。
        这里只负责发出 close，并把它从 registry 立即标记为非活跃，避免 close 完成前
        被 /internal/online 误判仍在播音。

        返回 True 表示确实 close 了一台在线的设备；False 表示设备本来就不在线。
        """
        mac = mac.lower()
        info = None
        async with self._lock:
            info = self._devices.get(mac)
            if info is not None:
                info.is_alive = False  # 先标非活跃，防止 close 前窗口被当在线播音
        if info is None:
            _log.info("disconnect_device: mac=%s not online (nothing to close)", mac)
            return False
        try:
            if info.websocket.client_state != WebSocketState.DISCONNECTED:
                await info.websocket.close(code=1000, reason=reason)
                _log.info("disconnect_device: closed mac=%s reason=%s", mac, reason)
            return True
        except Exception as e:
            _log.warning("disconnect_device: close failed mac=%s err=%s", mac, e)
            # close 失败也要尽力 unregister，让后续 stop 语义彻底
            try:
                await self.unregister(mac)
            except Exception:
                pass
            return True


# 全局单例
device_manager = DeviceManager(hello_timeout_seconds=600)
