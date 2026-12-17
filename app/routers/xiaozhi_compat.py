"""
xiaozhi-esp32 兼容层 — 让已烧好 xiaozhi 2.0.2 固件的设备能直接连新后台。

WebSocket 协议要点（基于 https://github.com/78/xiaozhi-esp32）：
- 客户端用 query 传 device_id/client_id/token：?device-id=<mac>&client-id=<uuid>&token=<hmac>
  新版用 WS subprotocol header（Device-Id / Client-Id / Authorization）
- 文本帧：JSON 指令（hello / listen / abort / iot / system）
- 二进制帧：Opus 编码的 16kHz/16bit 单声道音频（Version 1 直接 raw opus）

设备→服务端文本：
  {type:"hello", version, transport, audio_params}
  {type:"listen", state:"start"|"stop", mode:"auto"|"manual", session_id, text?}
  {type:"abort", reason}
服务端→设备文本：
  {type:"hello", session_id, audio_params}
  {type:"listen", state:"started"|"stopped"}
  {type:"stt", text}
  {type:"llm", emotion, text}
  {type:"tts", state:"start"|"stop"|"sentence_start", text?}
服务端→设备二进制：opus 帧列表
"""
import secrets
import string
import hmac
import hashlib
import json
import logging
import asyncio
from datetime import datetime

_log = logging.getLogger("ai_seller.xiaozhi")

from fastapi import APIRouter, Depends, Header, Request, WebSocket, WebSocketDisconnect, Query, status
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketState

from app.services.device_manager import DeviceManager, DeviceInfo, device_manager

from app.db import get_db, SessionLocal
from app.models import Device, AuditLog
from app.config import settings

router = APIRouter(prefix="/api/xiaozhi", tags=["xiaozhi-compat"])

log = logging.getLogger("xiaozhi.ws")

# 公网基地址：由环境变量 FANYUE_PUBLIC_BASE 配置（默认占位 example.com）
_PUBLIC_BASE = settings.public_base.rstrip("/")
_WS_BASE = _PUBLIC_BASE.replace("https://", "wss://").replace("http://", "ws://")

# WebSocket 占位 URL — 固件只用来 NVS 缓存
WS_PLACEHOLDER_URL = f"{_WS_BASE}/api/xiaozhi/ws"
# av64j: 独立常驻控制长连接地址（复刻参考站③卖货控制通道）— 固件开机即连、常驻保活
CONTROL_PLACEHOLDER_URL = f"{_WS_BASE}/api/xiaozhi/control"

# av64s：每台设备后台播音队列的待播上限。点赞/礼物/进人风暴时只保留最新 N 条，
# 正在播的长话术绝不打断，多余陈旧排队项从队首丢弃，防止几十条陈旧欢迎连播太久。
_MAX_QUEUED_SPEAK = 6

# 给固件用的占位 token 密钥
WS_TOKEN_SECRET = settings.secret_key + ":xiaozhi"


# ============================================================
# MCP 控屏（2026-09-03 av64d 待机黑屏/开播一键唤醒）
# xiaozhi v2 固件自带 MCP server（JSON-RPC 2.0，经 type:"mcp" 帧承载 payload 字符串），
# 注册了 self.screen.set_brightness(0~100)。服务端据此实现：
#   - 下播待机 → 亮度 0（黑屏），WS 保持连接
#   - 点开播  → 亮度 100（亮屏）+ 开场话术 TTS，无需人工碰设备
# 注意：xiaozhi 固件 idle 断线后不会自动重连（按需建连），所以下播不再踢 WS。
# OLED 屏（无背光）固件不注册该工具 → 调用会收到 MCP 错误回复（走 [ws] mcp 日志可见）。
# ============================================================
import itertools as _it
_mcp_id = _it.count(1)


def _mcp_frame(method: str, params):
    obj = {"jsonrpc": "2.0", "id": next(_mcp_id), "method": method}
    if params is not None:
        obj["params"] = params
    return {"type": "mcp", "payload": json.dumps(obj, ensure_ascii=False)}


async def _ws_send_mcp(info, method: str, params) -> bool:
    try:
        ws = info.websocket
        if (ws.client_state != WebSocketState.CONNECTED
                or ws.application_state != WebSocketState.CONNECTED):
            return False
        await ws.send_json(_mcp_frame(method, params))
        return True
    except Exception as e:
        log.warning("mcp send failed mac=%s method=%s err=%s", info.mac, method, e)
        return False


async def device_screen(mac: str, on: bool) -> bool:
    """亮屏（brightness=100）/黑屏（brightness=0）。设备离线或固件无该工具返回 False。"""
    info = device_manager.get(mac)
    if info is None:
        log.info("device_screen: mac=%s offline (skip, on=%s)", mac, on)
        return False
    ok = await _ws_send_mcp(info, "tools/call", {
        "name": "self.screen.set_brightness",
        "arguments": {"brightness": 100 if on else 0},
    })
    log.info("device_screen mac=%s on=%s sent=%s", mac, on, ok)
    return ok


async def device_stop_auto_speak(mac: str, *, dark: bool = False) -> bool:
    """暂停软开关（av69，2026-09-06）：掐断正在播的话 + 清空排队待播话术。

    不熄屏（dark=False，暂停时屏幕仍亮，观众互动照常展示）。WS 保持连接不断。
    说明：清空的是暂停瞬间已排队的"历史话术"（此时全停，设备立刻闭嘴）；
    暂停期间用户再点「老板说」，是 internal/speak 事后新投递的 manual 新话术，
    与这里的清空无竞争、仍能正常播 —— 这正符合"暂停时老板手动指挥仍可说话"。
    """
    info = device_manager.get(mac)
    if info is None:
        log.info("stop_auto_speak: mac=%s offline (nothing to do)", mac)
        return False
    # 掐断正在播：直接发 tts stop（设备端立即闭嘴）；worker 后续逐句检查也会因
    # paused 掐断剩余分句，双保险。
    try:
        if info.websocket.client_state == WebSocketState.CONNECTED:
            await info.websocket.send_json({"type": "tts", "state": "stop"})
    except Exception:
        pass
    _q: asyncio.Queue = info.speak_jobs
    dropped = 0
    while True:
        try:
            _q.get_nowait()
            _q.task_done()
            dropped += 1
        except Exception:
            break
    if dropped:
        log.info("stop_auto_speak: mac=%s dropped %d queued speak jobs", mac, dropped)
    try:
        info.rate_controller.reset()
    except Exception:
        pass
    if dark:
        try:
            await device_screen(mac, on=False)
        except Exception:
            log.exception("stop_auto_speak dark screen failed mac=%s", mac)
    return True


async def device_mute_and_dark(mac: str) -> bool:
    """下播待机（av69 bug 修复，2026-09-06）：设备立即安静 + 熄屏，WS 保持连接不断。

    三层停工：
      1) 发 tts stop 掐断"正在播"的那一句（设备端立即闭嘴）；
      2) 清空 speak_jobs 队列（含 manual）—— 排队的陈旧话术全部丢弃，
         不再一条条连播下去（这正是"关播后设备还一直说话"的直接元凶）；
      3) 速率控制器清空待发音频帧 + 屏幕亮度归零。
    """
    info = device_manager.get(mac)
    if info is None:
        log.info("mute_and_dark: mac=%s offline (nothing to do)", mac)
        return False
    # 1) 掐断正在播：tts stop
    try:
        if info.websocket.client_state == WebSocketState.CONNECTED:
            await info.websocket.send_json({"type": "tts", "state": "stop"})
    except Exception:
        pass
    # 2) 清空排队待播话术（av69 核心）：不再连播陈旧话术
    _q: asyncio.Queue = info.speak_jobs
    dropped = 0
    while True:
        try:
            _q.get_nowait()
            _q.task_done()
            dropped += 1
        except Exception:
            break
    if dropped:
        log.info("mute_and_dark: mac=%s dropped %d queued speak jobs", mac, dropped)
    # 3) 清发送队列 + 熄屏
    try:
        info.rate_controller.reset()
    except Exception:
        pass
    return await device_screen(mac, on=False)


async def device_probe_mcp(info) -> None:
    """连接后探测设备 MCP 能力（initialize + tools/list），回复走 [ws] mcp 日志。"""
    await _ws_send_mcp(info, "initialize", {
        "capabilities": {},
        "clientInfo": {"name": "fanyue-server", "version": "1.0"},
    })
    await asyncio.sleep(0.5)
    await _ws_send_mcp(info, "tools/list", {})


async def _on_device_ready(info) -> None:
    """设备注册后异步执行：探测 MCP 能力 + 按当前 live_mode 决定亮屏/黑屏。

    av64e：设备在导播运行期间上电/重连（固件会自动重连）时——
    若 live_mode == auto（导播开着），亮屏后直接通知 8888 触发开场话术，
    实现"插上设备 + 导播开着 → 设备自动开播说话"，无需人工再点导播。
    """
    mac = info.mac
    try:
        await asyncio.sleep(1.5)
        await device_probe_mcp(info)
        db = SessionLocal()
        try:
            row = db.query(Device.id, Device.live_mode) \
                .filter(Device.mac == mac).first()
        finally:
            db.close()
        live = bool(row) and row[1] == "auto"
        await asyncio.sleep(0.5)
        await device_screen(mac, on=live)
        log.info("on_device_ready mac=%s live=%s -> screen %s", mac, live,
                 "ON" if live else "OFF(standby dark)")
        if live and row:
            dev_id = int(row[0])
            try:
                import threading as _th

                def _notify_open_line():
                    try:
                        import urllib.request as _ur
                        req = _ur.Request(
                            "http://127.0.0.1:8888/admin/open-line",
                            data=('{"device_id": %d}' % dev_id).encode(),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        _ur.urlopen(req, timeout=3).read()
                    except Exception as e:
                        log.warning(
                            "notify open-line after ready device=%s failed (non-fatal): %s",
                            dev_id, e)

                _th.Thread(target=_notify_open_line, daemon=True).start()
            except Exception:
                log.exception("ready open-line notify failed mac=%s", mac)
    except Exception:
        log.exception("on_device_ready failed mac=%s", mac)


# ============================================================
# 活跃 WebSocket 注册表 — 供 /internal/xiaozhi/speak 等内部接口
# 通过 mac 找到该设备当前活跃的 WebSocket 连接（如果有）
# ============================================================
#
# 多设备并发：dict[mac] -> {"ws": WebSocket, "rc": AudioRateController, "since": datetime}
# 同一 mac 重复连接时后者覆盖前者（xiaozhi 固件每次只保持一条 WS）
#
# 重要：WebSocket 对象不能 pickle 也不能跨进程传，这里只服务于
# 同进程（8000）的内部调用；8888 barrage 进程通过 HTTP /internal/xiaozhi/speak
# 跨进程触发。
#
# 2026-08-27 重构：改用 DeviceManager（app/services/device_manager.py）
# 优势：dataclass + asyncio.Lock + 自动清理幽灵设备 + hello 超时检测
# 参考：https://github.com/sysgiven/AI-XiaoPi core/danmaku/device_manager.py
# 全局单例在 device_manager.py 末尾 device_manager = DeviceManager()


def _gen_activation_code() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(6))


def _gen_device_id() -> str:
    return "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(16))


def _make_ws_token(client_id: str, device_mac: str) -> str:
    msg = f"{client_id}|{device_mac}".encode()
    return hmac.new(WS_TOKEN_SECRET.encode(), msg, hashlib.sha256).hexdigest()


def _verify_ws_token(client_id: str, device_mac: str, token: str) -> bool:
    expected = _make_ws_token(client_id, device_mac)
    return hmac.compare_digest(expected, token or "")


# ============================================================
# HTTP: /api/xiaozhi/ota
# ============================================================

@router.post("/ota")
async def xiaozhi_ota(
    request: Request,
    device_id: str = Header(..., alias="Device-Id"),
    client_id: str = Header(..., alias="Client-Id"),
    activation_version: str = Header("1", alias="Activation-Version"),
    db: Session = Depends(get_db),
):
    """xiaozhi 设备开机握手"""
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    current_version = body.get("application", {}).get("version", "0.0.0")
    hardware_model = body.get("chip_model_name", "esp32-s3")
    mac = device_id.strip().lower()

    dev = db.query(Device).filter(Device.mac == mac).first()
    is_first_activation = dev is None

    if dev is None:
        dev = Device(
            device_id=_gen_device_id(),
            mac=mac,
            client_id=client_id,
            hardware_model=hardware_model,
            firmware_version=current_version,
            status="active",
            last_seen_at=datetime.utcnow(),
            last_ip=request.client.host if request.client else None,
        )
        db.add(dev)
        db.flush()
    else:
        dev.client_id = client_id
        dev.firmware_version = current_version
        dev.last_seen_at = datetime.utcnow()
        dev.last_ip = request.client.host if request.client else None

    need_activation = is_first_activation or (dev.customer_id is None)
    activation_payload = None
    if need_activation:
        code = _gen_activation_code()
        dev.activation_code = code
        activation_payload = {
            "code": code,
            "url": f"{_PUBLIC_BASE}/client/bind?mac={mac}",
            "message": f"请在客户端输入激活码 {code} 绑定设备",
        }

    db.add(AuditLog(
        actor_type="device", actor_id=dev.id, action="xiaozhi_ota",
        target=mac,
        detail=f"first={is_first_activation} need_act={need_activation} v={current_version} hw={hardware_model}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()

    # 2026-08-27 注：force=1 升级方案会让设备下载 dummy.bin 并触发 esp_restart()
    # **风险太高**（可能让固件卡升级流程），改用 hello_timeout=600s 让设备
    # 在线状态保持更久，避免因服务端误判导致设备反复被踢。
    firmware_payload = {"version": current_version, "url": None}

    return {
        "firmware": firmware_payload,
        "websocket": {
            "url": WS_PLACEHOLDER_URL,
            "token": _make_ws_token(client_id, mac),
            # av64j: 控制通道地址 — 固件 OTA 后把 websocket 子对象字段通用写入 NVS，
            # 固件独立控制长连接模块据此连 /api/xiaozhi/control（复刻参考站③卖货控制通道）
            "control_url": CONTROL_PLACEHOLDER_URL,
        },
        "activation": activation_payload,
        "server_time": {
            "timestamp": int(datetime.utcnow().timestamp() * 1000),
            "timezone": "Asia/Shanghai",
            "timezone_offset": 480,
            "unix_offset": 0,
        },
    }


@router.get("/ota")
async def xiaozhi_ota_get(
    device_id: str = Header(..., alias="Device-Id"),
    client_id: str = Header(..., alias="Client-Id"),
):
    return {
        "websocket": {
            "url": WS_PLACEHOLDER_URL,
            "token": _make_ws_token(client_id, device_id.strip().lower()),
            "control_url": CONTROL_PLACEHOLDER_URL,
        },
        "server_time": {
            "timestamp": int(datetime.utcnow().timestamp() * 1000),
            "timezone": "Asia/Shanghai",
            "timezone_offset": 480,
        },
    }


# ============================================================
# WebSocket: /api/xiaozhi/ws
# ============================================================

@router.websocket("/ws")
async def xiaozhi_ws(
    websocket: WebSocket,
    device_id: str = Query("", alias="device-id"),
    client_id: str = Query("", alias="client-id"),
    token: str = Query("", alias="token"),
    device_id_h: str | None = Header(None, alias="Device-Id"),
    client_id_h: str | None = Header(None, alias="Client-Id"),
    token_h: str | None = Header(None, alias="Authorization"),
):
    """xiaozhi 设备 WebSocket 入口 — STT/LLM/TTS 流水线

    校验策略：只校验 mac 在数据库里存在，client_id/token 不验
    （xiaozhi 固件 2.0.2 有 client_id 不一致 bug）
    """
    if not device_id:
        device_id = device_id_h or ""
    if not client_id:
        client_id = client_id_h or ""
    if not token and token_h:
        token = token_h.split(" ", 1)[-1] if token_h.lower().startswith("bearer ") else token_h

    mac = (device_id or "").strip().lower()

    # 先放行 WS（accept 必须先调用，否则不能 send/close）
    await websocket.accept()

    client_hello = None
    if not mac:
        # 真机 xiaozhi 2.0.2 固件连 WS 时不带 query/header device_id，
        # 身份在第一条 hello 消息的 device_id 字段里（旧版行为，必须兼容）
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=15)
            client_hello = json.loads(raw) if raw else {}
            mac = str(client_hello.get("device_id") or client_hello.get("deviceId") or "").strip().lower()
        except Exception:
            mac = ""

    if not mac:
        log.warning("ws reject: missing device_id")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="missing device-id")
        return

    db = SessionLocal()
    try:
        dev = db.query(Device).filter(Device.mac == mac).first()
        if dev is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown device")
            return

        if dev.customer_id is None:
            await websocket.send_json({
                "type": "error", "code": "not_bound",
                "message": "设备未绑定客户，请先在客户端输入激活码",
            })
            db.add(AuditLog(
                actor_type="device", actor_id=dev.id, action="xiaozhi_ws_reject",
                target=mac, detail="customer not bound", ip=None,
            ))
            db.commit()
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="not bound")
            return

        # ---- 接受连接（前面已经 accept 过）----
        dev.last_seen_at = datetime.utcnow()
        session_id = secrets.token_hex(8)
        db.add(AuditLog(
            actor_type="device", actor_id=dev.id, action="xiaozhi_ws_open",
            target=mac, detail=f"client_id={client_id}", ip=None,
        ))
        db.commit()
        log.info("ws open mac=%s customer_id=%s", mac, dev.customer_id)

        await websocket.send_json({
            "type": "hello",
            "session_id": session_id,
            "transport": "websocket",
            "server_time": int(datetime.utcnow().timestamp()),
            "audio_params": {
                "format": "opus",
                "sample_rate": 16000,
                "channels": 1,
                "frame_duration": 60,
            },
        })

        # 小智 2.0.2 固件 boot 后期望 server 立即推 listen started，否则会主动断开
        await websocket.send_json({
            "type": "listen",
            "state": "started",
            "session_id": session_id,
        })

        # ---- 接收循环 + 听音流水线 ----
        from app.services import audio, stt, tts
        from app.services.audio_rate_controller import AudioRateController
        from app.services.xiaozhi_pipeline import (
            DialogueHistory, PipelineRunner, AbortSignal,
        )

        # 音频流控器：按 60ms/帧节奏推送 opus，防止设备缓冲溢出丢帧
        rate_controller = AudioRateController(websocket, frame_duration_ms=60, pre_buffer=5)
        await rate_controller.start()

        # 注册到 DeviceManager，供 /internal/speak 等内部接口通过 mac 找到本连接
        # 注意：rate_controller 在 ws 关闭时由 finally 里 stop()，所以这里一并注册
        # DeviceManager.register 内部已处理"同 mac 重复连接踢旧"（替代旧 Bug 3 修复）
        new_info = DeviceInfo(
            device_id=dev.id,
            mac=mac,
            customer_id=dev.customer_id,
            client_id=client_id,
            websocket=websocket,
            rate_controller=rate_controller,
        )
        await device_manager.register(new_info)
        log.info("ws registered mac=%s customer_id=%s", mac, dev.customer_id)
        # av64d：注册后异步做 MCP 能力探测 + 按直播态亮屏/待机黑屏（不阻塞收流）
        # av64e：修复 NameError（原引用未定义的 info 导致每条连接 3s 内被服务端关闭，
        #        导播 TTS 全部 "Cannot call send once a close message has been sent"）
        asyncio.create_task(_on_device_ready(new_info))

        # 多轮对话历史（每设备独立；带持久化上下文）
        # 角色选择：device.ai_role / custom_prompt 决定 system_prompt（客户在客户中心可切换）
        # 2026-08-29：统一走 build_system_prompt（人设 + 卖货三步规则 + 启用话术注入）
        # 2026-09-07：AI 角色页下线，人设改由直播话术配置 SpeechConfig.persona_prompt 承载
        from app.services.role_prompts import (
            build_system_prompt, device_speech_persona,
        )
        from sqlalchemy import or_ as _or
        try:
            from app.models import ScriptItem as _SI
            _scripts = (
                db.query(_SI)
                .filter(_SI.enabled == True)  # noqa: E712
                .filter(_or(_SI.customer_id == dev.customer_id, _SI.customer_id.is_(None)))
                .order_by(_SI.sort_order.asc(), _SI.id.asc())
                .all()
            )
            _product_context = "\n".join(
                f"【{s.product_name}·{s.title}】{s.content}" for s in _scripts
            )
        except Exception:
            _product_context = ""
        system_prompt = build_system_prompt(
            getattr(dev, "ai_role", None) or "默认助手",
            product_context=_product_context,
            custom_prompt=getattr(dev, "custom_prompt", None)
            if getattr(dev, "role_prompt_mode", "preset") == "custom" else None,
            persona_prompt=device_speech_persona(db, dev),
            sales_mode=getattr(dev, "sales_mode", None),
        )
        dialogue = DialogueHistory(
            system_prompt=system_prompt,
            max_messages=20,
            db=db,
            device_id=dev.id,
            customer_id=dev.customer_id,
        )
        # 打断信号
        abort_signal = AbortSignal()

        # TTS 音色（2026-08-29 角色×音色联动 + 音色跟随服务商）：
        # 优先级：设备自定义/客户自选 voice > 角色在当前 provider 下的映射音色
        #        > 启用的 provider 默认 voice > None
        # resolve_device_voice 统一解析（见 tts_voices.py），角色 edge 音色
        # 不会误传给豆包等付费 provider（按 provider_kind 映射）。
        from app.services.tts_voices import resolve_device_voice
        tts_voice = resolve_device_voice(db, dev)
        if not tts_voice:
            try:
                from app.models import TTSProvider
                prov = db.query(TTSProvider)\
                        .filter_by(enabled=True)\
                        .order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).first()
                if prov and prov.extra_config:
                    try:
                        d = json.loads(prov.extra_config)
                        tts_voice = d.get("voice")
                    except Exception:
                        pass
            except Exception:
                pass

        async def _do_pipeline(pcm: bytes) -> None:
            """pcm -> stt -> 流式 llm -> 流式 tts -> 回推二进制"""
            import time as _time
            _t0 = _time.time()
            _log.info(f"[pipeline] start pcm_bytes={len(pcm)} device={dev.id}")
            # 1) STT
            try:
                _t_stt0 = _time.time()
                text = stt.transcribe(pcm, sample_rate=16000, db=db, device_id=dev.id)
                _log.info(f"[pipeline] stt.done text_len={len(text or '')} elapsed_ms={int((_time.time()-_t_stt0)*1000)}")
            except Exception as e:
                _log.debug(f"[pipeline] STT error: {e!r}")
                text = ""
            text = (text or "").strip()
            _log.debug(f"[pipeline] STT result: {text!r}")
            if not text:
                # STT 空结果：设备 VAD 误触发（环境底噪/TTS 尾音）。不入对话历史、不调 LLM/TTS。
                # 给设备发 listen started 让它继续等真用户语音。
                _log.info(f"[pipeline] STT empty, skip pipeline (pcm_bytes={len(pcm)})")
                try:
                    await websocket.send_json({"type": "stt", "text": "", "session_id": session_id})
                except Exception:
                    pass
                try:
                    await websocket.send_json({"type": "listen", "state": "started", "session_id": session_id})
                except Exception:
                    pass
                return
            await websocket.send_json({"type": "stt", "text": text})

            # 2) 流式 LLM + 流式 TTS
            runner = PipelineRunner(
                conn=websocket,
                dialogue=dialogue,
                rate_controller=rate_controller,
                db=db,
                customer_id=dev.customer_id,
                device_id=dev.id,
                system_prompt=system_prompt,
                abort_signal=abort_signal,
                tts_voice=tts_voice,
            )
            try:
                result = await runner.run(text)
                _log.debug(f"[pipeline] LLM reply: {result.reply_text!r} tokens=p{result.prompt_tokens}/c{result.completion_tokens} tools={len(result.tool_calls)} aborted={result.aborted}")
                if result.error:
                    _log.debug(f"[pipeline] LLM error: {result.error}")
            except Exception as e:
                import traceback
                _log.debug(f"[pipeline] OUTER error: {e!r}")
                traceback.print_exc()
                try:
                    # xiaopi 风格统一错误码：upstream_error / pipeline_error / etc.
                    from app.services.protocol_xiaopi import error_dict
                    err_code = "upstream_error" if "LLM" in str(e) or "TTS" in str(e) else "pipeline_error"
                    await websocket.send_json(error_dict(
                        code=err_code,
                        message=str(e)[:200],
                        session_id=cur_session,
                    ))
                except Exception:
                    pass
            finally:
                _log.info(f"[pipeline] end total_ms={int((_time.time()-_t0)*1000)}")

        audio_frames: list[bytes] = []
        listening = False
        orphan_frames = 0  # 未处于 listening 状态时收到的二进制帧计数
        listen_mode = "auto"  # auto/manual
        cur_session = session_id
        last_interaction = datetime.utcnow()
        audio_bytes_total = 0
        stt_text_total = ""
        # 服务端兜底 VAD：listen start 后最多 8 秒，强制触发一次流水线
        MAX_LISTEN_SECONDS = 8
        listen_started_at: datetime | None = None

        # ---- 直播模式麦克风静音 ----
        # live_mode=auto（直播助手开启）时，设备麦克风拾到的多是直播间节目声，
        # 会触发 STT→LLM→TTS 让 AI 在直播间跟节目对白接话（烧钱+抢话）。
        # 直播期间丢弃麦克风音频帧，只保留弹幕→TTS 链路。每 5s 重读 DB，
        # 客户在客户端停掉直播助手后麦克风立即恢复（无需重连/重启）。
        import time as _time_loop
        LIVE_MIC_CHECK_INTERVAL = 5.0
        # 麦克风静音条件（丢弃现场声，不送 STT→LLM→TTS 应答）：
        #   1) live_mode==auto（直播中，弹幕→TTS 为主，现场声多为直播间节目声）
        #   2) manual_wake==True（人工唤醒开关开：屏蔽外界现场声被识别应答）
        # 注意：仅服务端丢弃上行音频，不影响固件本地唤醒词检测，唤醒词「你好小智」仍可用
        live_mic_muted = dev.live_mode == "auto" or bool(getattr(dev, "manual_wake", False))
        live_mic_checked_at = 0.0
        live_mic_dropped = 0  # 被丢弃的音频帧计数（打日志用）
        if live_mic_muted:
            _log.info(f"[ws] live mic muted on connect (live_mode={dev.live_mode} manual_wake={getattr(dev, 'manual_wake', False)}) mac={mac}")

        try:
            while True:
                # 服务端 VAD 兜底：listen 超过 8 秒且累积了音频，强制触发一次流水线
                # （含 orphan 兜底：固件 auto 模式可能不发 listen start，持续来音频也按 listening 处理）
                pending = listening or (orphan_frames > 0 and len(audio_frames) > 0)
                if pending and listen_started_at and audio_frames:
                    elapsed = (datetime.utcnow() - listen_started_at).total_seconds()
                    if elapsed >= MAX_LISTEN_SECONDS:
                        _log.info(f"[ws] server-side VAD timeout ({elapsed:.1f}s), force pipeline with {len(audio_frames)} frames / {audio_bytes_total} bytes listening={listening}")
                        listening = False
                        listen_started_at = None
                        orphan_frames = 0
                        if audio_frames:
                            try:
                                pcm = audio.decode_opus_to_pcm(audio_frames, sample_rate=16000, channels=1)
                                _log.debug(f"[ws] opus decoded to {len(pcm)} bytes pcm")
                            except Exception as e:
                                _log.debug(f"[ws] opus decode failed: {e!r}")
                                pcm = b""
                            if pcm:
                                await _do_pipeline(pcm)
                            audio_frames = []
                            audio_bytes_total = 0

                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break

                last_interaction = datetime.utcnow()

                if "text" in msg:
                    try:
                        payload = json.loads(msg["text"])
                    except Exception:
                        payload = {"raw": msg["text"]}

                    cmd = payload.get("type", "unknown")

                    if cmd == "hello":
                        # 设备再发 hello 时回个 ack
                        await websocket.send_json({
                            "type": "hello", "session_id": cur_session, "transport": "websocket",
                        })

                    elif cmd == "listen":
                        state = payload.get("state", "")
                        # 2026-08-29 升 INFO：排查"语音只播一两个字"是否设备播放中自己开了拾音
                        _log.info(f"[ws] listen {state} mode={payload.get('mode')} session={payload.get('session_id')}")
                        if state == "start":
                            listening = True
                            listen_mode = payload.get("mode", "auto")
                            cur_session = payload.get("session_id") or cur_session
                            audio_frames = []
                            stt_text_total = ""
                            listen_started_at = datetime.utcnow()
                            # 每次 listen start 时清掉 abort 标志（新一轮对话）
                            abort_signal.clear()
                            await websocket.send_json({
                                "type": "listen", "state": "started", "session_id": cur_session,
                            })
                        elif state == "stop":
                            # 触发一次流水线
                            listening = False
                            listen_started_at = None
                            await websocket.send_json({
                                "type": "listen", "state": "stopped", "session_id": cur_session,
                            })
                            _log.debug(f"[ws] listen stop, audio_frames={len(audio_frames)}, total_bytes={sum(len(f) for f in audio_frames)}")
                            if audio_frames:
                                try:
                                    pcm = audio.decode_opus_to_pcm(audio_frames, sample_rate=16000, channels=1)
                                    _log.debug(f"[ws] opus decoded to {len(pcm)} bytes pcm")
                                except Exception as e:
                                    log.warning("opus decode failed: %s", e)
                                    pcm = b""
                                if pcm:
                                    await _do_pipeline(pcm)
                            audio_frames = []
                        elif state == "detect":  # 唤醒词检测
                            pass

                    elif cmd == "abort":
                        # 设备打断当前 TTS：设 abort + 清流控队列 + 发 tts stop
                        # 2026-08-29 升 INFO：排查"语音只播一两个字"是否设备侧打断导致
                        _log.info(f"[ws] abort received, reason={payload.get('reason')}")
                        abort_signal.set()
                        try:
                            rate_controller.reset()  # 清空待发送队列
                        except Exception:
                            pass
                        await websocket.send_json({
                            "type": "tts", "state": "stop", "session_id": cur_session,
                        })
                        listening = False
                        audio_frames = []

                    elif cmd == "iot":
                        # 设备状态上报，先吞了
                        pass

                    elif cmd == "system":
                        # 设备控制命令
                        pass

                    elif cmd == "mcp":
                        # 设备 MCP 回复（tools/list 结果 / tools/call 结果或错误）：
                        # 记日志观察固件能力（是否注册了 self.screen.set_brightness 等）
                        _pl = payload.get("payload")
                        log.info("[ws] mcp reply mac=%s payload=%s", mac, str(_pl)[:600])

                    else:
                        # 兜底 ack
                        await websocket.send_json({
                            "type": "ack", "echo": cmd, "ts": int(datetime.utcnow().timestamp()),
                        })

                elif "bytes" in msg:
                    # 直播模式静音检查：每 5s 重读一次 live_mode + manual_wake（热生效）
                    now_ts = _time_loop.time()
                    if now_ts - live_mic_checked_at >= LIVE_MIC_CHECK_INTERVAL:
                        live_mic_checked_at = now_ts
                        try:
                            _dev_fresh = db.query(Device.live_mode, Device.manual_wake).filter(Device.id == dev.id).first()
                            new_muted = bool(_dev_fresh) and (_dev_fresh[0] == "auto" or bool(_dev_fresh[1]))
                        except Exception:
                            new_muted = live_mic_muted  # 查询失败保持现状
                        if new_muted != live_mic_muted:
                            _log.info(f"[ws] live mic {'MUTED' if new_muted else 'UNMUTED'} (live_mode/manual_wake changed) mac={mac}")
                            live_mic_muted = new_muted

                    # 直播/人工唤醒屏蔽：丢弃麦克风音频帧，不进 STT/LLM（弹幕 TTS 不受影响）
                    if live_mic_muted:
                        live_mic_dropped += 1
                        if live_mic_dropped % 500 == 1:
                            _log.info(f"[ws] mic muted (live/manual_wake), dropped frames={live_mic_dropped} mac={mac}")
                        # 清掉可能残留的半截音频，防止恢复后把直播声误送识别
                        if audio_frames:
                            audio_frames = []
                            audio_bytes_total = 0
                            listening = False
                            listen_started_at = None
                        continue

                    # 观测点：不管 listening 与否，每 50 帧打一条 info，确认上行音频是否到达应用层
                    audio_bytes_total += len(msg["bytes"])
                    if not listening:
                        # 未处于 listen start 状态时也计数，避免音频被静默丢弃无迹可循
                        orphan_frames += 1
                        if orphan_frames % 50 == 1:
                            _log.info(f"[ws] binary frames while NOT listening: count={orphan_frames} bytes={audio_bytes_total} (可能固件auto模式未发listen start)")
                        # 兜底：未 listening 但持续来音频，视为 auto 模式，直接收
                        audio_frames.append(msg["bytes"])
                        listen_started_at = listen_started_at or datetime.utcnow()
                        if len(audio_frames) >= 250:  # 250帧*60ms=15s，超过服务端VAD上限，截断触发
                            pass  # 交给下方VAD逻辑统一处理
                    else:
                        audio_frames.append(msg["bytes"])
                        if len(audio_frames) % 50 == 1:
                            _log.info(f"[ws] audio frames={len(audio_frames)} total={audio_bytes_total}")

        except WebSocketDisconnect:
            pass
        except Exception as e:
            log.exception("ws loop error mac=%s: %s", mac, e)
        finally:
            # 关停音频流控后台协程
            try:
                await rate_controller.stop()
            except Exception:
                pass
            # 反注册：必须在 rate_controller.stop() 之后，否则并发 send 会出错
            removed = await device_manager.unregister(mac)
            if removed is not None:
                log.info("ws unregistered mac=%s (was online since %s)", mac, removed.connected_at)
            # av64s：取消"本连接"的后台播音 worker。断开后不许再往已断的 ws/rc 推帧；
            # 直接引用本连接的 new_info.speak_worker（而非 removed），确保设备重连、
            # 旧连接被替换时，旧连接自己的 worker 一定被取消、不再消费队列。
            try:
                _w = getattr(new_info, "speak_worker", None)
                if _w is not None and not _w.done():
                    _w.cancel()
                    log.info("ws close cancelled speak_worker mac=%s", mac)
            except Exception:
                pass
            try:
                if websocket.client_state != WebSocketState.DISCONNECTED:
                    await websocket.close()
            except Exception:
                pass
            dev.last_seen_at = datetime.utcnow()
            db.add(AuditLog(
                actor_type="device", actor_id=dev.id, action="xiaozhi_ws_close",
                target=mac,
                detail=f"audio_bytes={audio_bytes_total} client_id={client_id}",
                ip=None,
            ))
            db.commit()
            log.info("ws close mac=%s audio_bytes=%d", mac, audio_bytes_total)
    finally:
        db.close()


# ============================================================
# WebSocket: /api/xiaozhi/control  —  独立常驻控制通道（av64j）
# 设备开机即连、断线自动重连；只承载服务端→设备的轻量开播/停播指令，
# 不承载语音流。用于免人工唤醒：broadcast_start 时若主语音 WS 离线但此通道
# 在线，服务端经此通道发 start → 固件拉起主语音 WS 自动进入开播。
# 协议见 app/services/control_channel.py 头注释。
# ============================================================

# av93：设备控制通道上线后延迟多久自动发 start 拉起主语音 WS
_WAKE_DELAY_S = 1.5


@router.websocket("/control")
async def xiaozhi_control_ws(
    websocket: WebSocket,
    device_id: str = Query("", alias="device-id"),
    client_id: str = Query("", alias="client-id"),
    device_id_h: str | None = Header(None, alias="Device-Id"),
    client_id_h: str | None = Header(None, alias="Client-Id"),
):
    """xiaozhi 设备控制通道入口 — 轻量常驻信令，无语音。"""
    if not device_id:
        device_id = device_id_h or ""
    if not client_id:
        client_id = client_id_h or ""
    mac = (device_id or "").strip().lower()

    await websocket.accept()

    if not mac:
        log.warning("control ws reject: missing device_id")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="missing device-id")
        return

    db = SessionLocal()
    try:
        dev = db.query(Device).filter(Device.mac == mac).first()
        if dev is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown device")
            return
        # 控制通道不要求客户绑定（未绑定也连，便于后续展示/引导绑定），
        # 但绑定后才接收 start 指令（在 send_command 上层已把关）。

        from app.services.control_channel import control_channel

        await control_channel.register(mac, websocket)
        dev.last_seen_at = datetime.utcnow()
        db.add(AuditLog(
            actor_type="device", actor_id=dev.id, action="xiaozhi_control_open",
            target=mac, detail=f"client_id={client_id}", ip=None,
        ))
        db.commit()
        log.info("control ws open mac=%s customer_id=%s", mac, dev.customer_id)

        # 上线即上报：主语音 WS 此时可能未连（idle），服务端据此可知设备物理在线。
        try:
            await websocket.send_json({
                "type": "hello", "channel": "control",
                "server_time": int(datetime.utcnow().timestamp()),
            })
        except Exception:
            pass

        # ---- av92/av93 免人工唤醒：控制通道一连上，主动发 start 拉起主语音 WS ----
        # 固件主语音 WS 只在"按键/唤醒词/控制指令"时才建连，开机不会自动连。
        # 不主动唤醒的话 device_manager 里永远没有这台设备 → /internal/speak 恒返回
        # device_offline → 不推话术 → 设备"一直聆听中、不播报、屏幕无字"（av92 故障根因）。
        try:
            from app.services.control_channel import wake_coordinator
            wake_coordinator.ensure_watch_task()

            async def _auto_wake(_mac: str = mac) -> None:
                await asyncio.sleep(_WAKE_DELAY_S)
                try:
                    await wake_coordinator.wake(_mac, reason="control-online")
                except Exception as _e:
                    log.warning("control auto-wake failed mac=%s err=%s", _mac, _e)

            asyncio.create_task(_auto_wake())
        except Exception as e:
            log.warning("control auto-wake schedule failed mac=%s err=%s", mac, e)

        # 常驻接收循环：控制通道基本只收心跳/状态，断开由 finally 兜底
        # av108（方案A 防御性加固）：原 timeout=120 偏短且判据单薄 ——
        #   ① 固件用 ESP-IDF esp_transport_ws，ping/pong 全在传输层自动完成，
        #      应用层 receive_text() **看不到** pong，故"没有文本帧"并不代表链路已死；
        #   ② 设备正常待机时可能长时间不上报任何应用层消息 → 120s 一到就误判、主动断开；
        #   ③ 一旦断开，设备要重连，期间两条通道同时离线 → 后台闪"设备离线"。
        # 现放宽到 180s（仍能兜住真死的连接），并且 ping 探测不再把"发出去"当成功，
        # 而是用 touch 记录时刻，由宽限口径兜住重连空窗。
        _CTRL_IDLE_TIMEOUT_S = 180
        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=_CTRL_IDLE_TIMEOUT_S)
            except asyncio.TimeoutError:
                # 长时间无消息：发一次 ping 探测，若连接已死 receive 会抛异常退出
                try:
                    await websocket.send_json({"type": "ping"})
                    # av108：发出探测即代表链路此刻仍可写，刷新宽限记忆
                    control_channel.touch(mac)
                except Exception:
                    break
                continue
            # av108：收到任何帧都算"确实见过设备"，刷新宽限记忆（越新越准）
            control_channel.touch(mac)
            if not raw:
                continue
            # 设备可主动上报状态（如 entering_idle / speech_started），暂只记日志
            try:
                payload = json.loads(raw)
                log.info("control ws recv mac=%s payload=%s", mac, payload)
            except Exception:
                log.debug("control ws recv non-json mac=%s len=%d", mac, len(raw))
    except WebSocketDisconnect:
        log.info("control ws disconnect mac=%s", mac)
    except Exception as e:
        log.exception("control ws loop error mac=%s: %s", mac, e)
    finally:
        try:
            from app.services.control_channel import control_channel as _cc
            await _cc.unregister(mac)
        except Exception:
            pass
        try:
            if websocket.client_state != WebSocketState.DISCONNECTED:
                await websocket.close()
        except Exception:
            pass
        try:
            dev.last_seen_at = datetime.utcnow()
            db.add(AuditLog(
                actor_type="device", actor_id=dev.id, action="xiaozhi_control_close",
                target=mac, ip=None,
            ))
            db.commit()
        except Exception:
            pass
        log.info("control ws close mac=%s", mac)
        db.close()


# ============================================================
# 内部 HTTP: /internal/xiaozhi/speak
# 用途：8888 barrage 进程生成的 AI 回复 → POST 到 8000 主进程 → 推到设备 TTS 播音
# 安全：用 X-Internal-Token 共享密钥校验（与 settings.internal_token 比对）
# 设备离线时返回 delivered=false，由调用方决定是否落库 + 标记"未播音"
# ============================================================
# av64f：流式切句（对齐小智官方服务端"长文本按句流式 TTS"做法）
# 标点即断句点；短句（<12字）并入相邻句，避免 TTS 碎句导致合成跟不上播放。
_STREAM_PUNCT = ("。", "？", "！", "；", "，", "：", "\n", "?", "!", ";", ",", ":")


def _split_stream_sents(text: str, min_len: int = 12) -> list[str]:
    sents: list[str] = []
    buf = ""
    for ch in text or "":
        buf += ch
        if ch in _STREAM_PUNCT:
            sents.append(buf)
            buf = ""
    if buf.strip():
        sents.append(buf)
    merged: list[str] = []
    for s in sents:
        if merged and len(merged[-1]) < min_len:
            merged[-1] += s
        else:
            merged.append(s)
    if len(merged) > 1 and len(merged[-1]) < min_len:
        merged[-2] += merged[-1]
        merged.pop()
    return [s for s in merged if s.strip()]



# ============================================================
# av64s 语音断续修复（2026-09-04）：每设备"后台播音 worker + 任务队列"
# ------------------------------------------------------------
# 现象：直播时说话断断续续（说到一半被切断重头 / 一句话中间卡顿 / 开头就卡）。
# 根因：8888 侧多个并发播音源（导演定时/报时/防冷场 + 弹幕 process_barrage +
#       点赞/关注/礼物事件 _director_event_fire）同时 POST 到同一台设备的
#       /internal/speak，各自"灌帧 + drain_then_stop"，多路交错发 tts start/stop
#       互相掐断正在播的话。
# 修复：把"合成→灌帧→等本条真正播完→发 stop"整段串行化到每台设备的常驻后台 worker
#       （DeviceInfo.speak_jobs 队列 + speak_worker 协程）：
#       · 同一台设备同一时刻只有一条播音链在跑，旧话术必须说完，新话术排队不插队；
#       · /internal/speak 只【鉴权+查在线+投递】立即返回 → 8888 弹幕/导演/事件
#         循环与 boss-say 不会被长文案阻塞，也不触发 HTTP 超时。
# worker 随设备 WS 注册后由 _speak_ensure_worker 幂等拉起、随 WS 断开被 cancel。
# ============================================================
async def _speak_worker(info: "DeviceInfo") -> None:
    """单台设备常驻播音 worker：串行消费 speak_jobs，逐条完整播放。

    设备断开时此任务被 finally 里 cancel；播放中途设备瞬间离线时在任务内
    检测 ws 状态后跳过本条并继续取下一条（或阻塞等新任务）。
    """
    _q: asyncio.Queue = info.speak_jobs
    while True:
        job = await _q.get()
        try:
            await _playback_one_job(info, job)
        except asyncio.CancelledError:
            # 连接断开 → 直接退出，不继续消费
            raise
        except Exception as e:
            log.exception("[speak_worker] mac=%s playback failed: %s", info.mac, e)
            # 兜底：绝不让设备停在"正在播放"态
            try:
                if info.websocket.client_state == WebSocketState.CONNECTED:
                    await info.websocket.send_json({"type": "tts", "state": "stop"})
            except Exception:
                pass
        finally:
            _q.task_done()


def _speak_ensure_worker(info: "DeviceInfo") -> None:
    """确保该设备后台播音 worker 已启动（幂等）。WS 注册后 / internal/speak 首次投递前调用。"""
    w = info.speak_worker
    if w is None or w.done():
        info.speak_worker = asyncio.create_task(_speak_worker(info))


def _live_broadcast_state(mac: str) -> tuple:
    """直查 DB 该设备当前直播态：返回 (live_mode, live_paused)。全程不抛。

    av69（2026-09-06）：播音 worker 逐句检查的"事实源"。broadcast_pause / broadcast_stop
    都在 8000 进程先 commit 到 DB 再触发打断，worker 每次读到这里一定能拿到最新状态。
    用独立短 session，避免污染 worker 主 session 的 identity map / 事务。
    """
    try:
        _s = SessionLocal()
        try:
            row = _s.query(Device.live_mode, Device.live_paused).filter(Device.mac == mac).first()
            if row is None:
                return ("off", False)
            return (row[0] or "off", bool(row[1]))
        finally:
            _s.close()
    except Exception as e:
        log.warning("[speak_worker] read live state failed mac=%s err=%s", mac, e)
        return ("auto", False)  # 读失败放行，绝不误杀正在播的话


async def _playback_one_job(info: "DeviceInfo", job: dict) -> None:
    """把 job 里的一段话完整播给设备：tts_start → 逐句流式合成入队 → 等本条播完 → tts_stop。

    av64f 的流式切句逻辑原封不动搬过来；av64s 只是把它放进 worker 串行执行，
    避免与其它并发播音源交错把正在播的话掐断。
    """
    mac = job.get("mac") or info.mac
    text = job.get("text") or ""
    voice_override = job.get("voice") or None
    session_id = job.get("session_id")
    ref_msg_id = job.get("ref_msg_id")
    ip = job.get("ip")
    # av69：播音来源。manual=老板说/人工指挥（paused 时仍放行）；
    # auto=弹幕/导演/事件/定时等 AI 自动话术（paused 或已下播即应被掐断）。
    src = (job.get("src") or "auto") if job else "auto"

    # 1) 排队等待期间设备可能已断开/被换连接 → 用最新 registry 状态
    cur = device_manager.get(mac)
    if cur is None:
        log.info("[speak_worker] mac=%s gone before play (text=%d chars)", mac, len(text))
        return
    ws = cur.websocket
    rc = cur.rate_controller
    if ws.client_state == WebSocketState.DISCONNECTED:
        log.info("[speak_worker] mac=%s ws closed before play (skip)", mac)
        return

    # 2) 独立 DB session（worker 常驻，不依赖任何 HTTP 请求的 session 生命周期）
    s = SessionLocal()
    try:
        dev = s.query(Device).filter(Device.mac == mac).first()
        if dev is None:
            log.warning("[speak_worker] mac=%s unknown device, drop", mac)
            return
        # 音色优先级：调用方 voice > 客户自选/角色映射（resolve_device_voice）
        voice = voice_override or None
        if not voice:
            try:
                from app.services.tts_voices import resolve_device_voice
                voice = resolve_device_voice(s, dev)
            except Exception:
                voice = None

        from app.services.tts import synthesize_opus_frames

        # 3) tts_start + 逐句流式合成入队
        await ws.send_json({"type": "tts", "state": "start", "text": text})
        sents = _split_stream_sents(text)
        total_frames = 0
        # av115（2026-09-18）⭐ 屏幕字幕"每条话术独立"：
        #   问题：av94 的累积拼接让字幕变成【上一条话术 + 本条话术】的长串，
        #         例：屏上显示「聊聊面条机的核心电机优势，欢迎来到直播间」，
        #         观众根本读不完整句，视觉上就是"字毫无规则"。
        #   修法：本条 job 开播前，先发一次【空字幕】把屏上旧文字清掉
        #         （text="" → SetChatMessage("assistant","") → lv_label_set_text 清空），
        #         随后本条的 sentence_start 从本条第一个分句开始累积。
        #   为什么必须清：1.54 常驻单标签是"原地替换"语义（FanyueCaptionDisplay），
        #         标签始终留着上一条的文字，不清就是两条拼一起。
        #   ⚠️ 只发文本帧，不碰 rc.send 音频帧 → 语音节奏零影响。
        try:
            await ws.send_json({"type": "tts", "state": "sentence_start", "text": ""})
        except Exception as _ce:
            log.warning("[speak_worker] caption clear failed mac=%s err=%s", mac, _ce)
        # av64t(2026-09-04)：同一句长话术被切出的多个分句，整条流只发【一次】
        # sentence_start（给首段做字幕/流头），后续分句不再重复发。此前每个分句
        # 都发一次 sentence_start，设备(小智固件)把每个分句当成"新的一句话"，
        # 每收到一次就重启/重置一次音频播放 → 句与句之间停顿 + 每段开头几个字
        # 解码不稳听不清。改成只发一次后，各分句 opus 帧连续 rc.send 拼成一段
        # 连续流，设备端看到的就是 tts start → 连续帧 → stop，行为等同 sents=1
        # 单句播放（已验证单句不卡、清楚）。仍保留流式逐句合成（避免超长整段
        # 一次合成阻塞），仅去掉会触发固件分段的重复 sentence_start。

        # av94（2026-09-10）屏幕字幕"累积拼接"：
        #   背景：av64t 为修「每个分句都发 sentence_start，固件把每分句当新一句、
        #         重启播放，导致句间卡顿」而改成"整条流只发一次"。副作用是屏幕
        #         永远停在第一句（94 字话术切 6 句，屏上只有第 ① 句）。
        #   修法：音频链路 rc.send 完全不动（保证语音节奏与 av64t 一致），只把每句
        #         累积追加进 caption_buf 后重发一次 sentence_start。
        #   设备端：application.cc L470 → display->SetChatMessage("assistant", text)
        #         → lcd_display.cc 气泡流分支仅 lv_label_set_text(chat_message_label_,
        #           content) 替换当前气泡文字，不新建气泡、不重启播放。
        caption_buf = ""
        _caption_sent = ""
        caption_sent_n = 0
        # av69（2026-09-06）逐句打断点：本条 job 播出过程中，若用户点了「暂停」或
        # 「关播」，worker 每播完一句、合成下一句前直查 DB 一次直播态，命中则立即
        # break + 发 tts stop —— 掐断正在播的这句话，而不是等整句说完。
        #   · auto 源：live_mode!=auto（已下播）或 live_paused（暂停）→ 掐断
        #   · manual 源（老板说）：仅已下播(live_mode!=auto)才掐断；暂停(soft)放行——
        #     参考站语义：暂停只是 AI 不主动播，老板手动指挥仍可说话。
        interrupted = False
        for seg in sents:
            # 合成中途设备断开 → 中止本条
            if ws.client_state == WebSocketState.DISCONNECTED:
                log.info("[speak_worker] mac=%s ws dropped mid-synth (break)", mac)
                break
            # —— 直播态抑制检查（逐句粒度）——
            try:
                lmode, lpaused = _live_broadcast_state(mac)
            except Exception:
                lmode, lpaused = ("auto", False)
            if lmode != "auto" or (lpaused and src != "manual"):
                interrupted = True
                log.info(
                    "[speak_worker] mac=%s SUPPRESSED mid-play src=%s live_mode=%s paused=%s "
                    "(interrupting current sentence)", mac, src, lmode, lpaused)
                break
            frames = await synthesize_opus_frames(
                text=seg, db=s, voice=voice, device_id=dev.id,
                target_sample_rate=16000,
            )
            if not frames:
                continue
            # av94：字幕逐句"累积"更新——本句追加进缓冲后整段重发。
            # 只发 sentence_start 文本，不碰音频帧 rc.send，故语音节奏完全不受影响。
            caption_buf += seg
            if caption_buf != _caption_sent:
                try:
                    await ws.send_json({"type": "tts", "state": "sentence_start", "text": caption_buf})
                    _caption_sent = caption_buf
                    caption_sent_n += 1
                    log.info("[speak_worker] mac=%s CAPTION#%d sent len=%d text=%r",
                             mac, caption_sent_n, len(caption_buf), caption_buf[:60])
                except Exception as _ce:
                    log.warning("[speak_worker] caption update failed mac=%s err=%s", mac, _ce)
            await rc.send(frames)
            total_frames += len(frames)

        if interrupted:
            # 已被暂停/关播掐断：不落"口播完成"审计，发 stop 让设备闭嘴即收尾
            try:
                if ws.client_state == WebSocketState.CONNECTED:
                    await ws.send_json({"type": "tts", "state": "stop"})
            except Exception:
                pass
            try:
                info.rate_controller.reset()
            except Exception:
                pass
            log.info("[speak_worker] mac=%s interrupted by pause/stop (src=%s)", mac, src)
            return

        if not total_frames:
            try:
                if ws.client_state == WebSocketState.CONNECTED:
                    await ws.send_json({"type": "tts", "state": "stop"})
            except Exception:
                pass
            log.info("[speak_worker] mac=%s no frames (text=%d chars)", mac, len(text))
            return

        # 4) 等本条真正播完（帧节奏 60ms/帧 + 余量）再发 stop —— worker 串行保证不掐后续
        timeout = max(total_frames * 0.06 + 15.0, 20.0)
        try:
            await rc.wait_drain(timeout=timeout)
        except Exception:
            pass
        try:
            if ws.client_state == WebSocketState.CONNECTED:
                await ws.send_json({"type": "tts", "state": "stop"})
        except Exception:
            pass

        # 5) 口播态打点 + 审计 + last_seen
        try:
            import time as _t
            dur = max(total_frames * 0.06 + 1.5, 3.0)
            device_manager.mark_speak_until(mac, _t.time() + dur)
        except Exception:
            pass
        try:
            s.add(AuditLog(
                actor_type="system", actor_id=0, action="xiaozhi_internal_speak",
                target=mac,
                detail=(f"text_len={len(text)} session_id={session_id} "
                        f"ref_msg_id={ref_msg_id} frames={total_frames}"),
                ip=ip,
            ))
            dev.last_seen_at = datetime.utcnow()
            s.commit()
        except Exception:
            s.rollback()
            log.exception("[speak_worker] audit commit failed mac=%s", mac)
        log.info("[speak_worker] mac=%s played text=%d chars frames=%d sents=%d captions=%d",
                 mac, len(text), total_frames, len(sents), caption_sent_n)
    finally:
        s.close()


@router.post("/internal/speak")
async def xiaozhi_internal_speak(
    request: Request,
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
    db: Session = Depends(get_db),
):
    """内部接口：把一段文字排入指定设备的播音队列，立即返回。

    av64s 改为异步播音队列：这里只负责【鉴权 + 查设备在线 + 投递】并立即返回
    （delivered=true，乐观）。真正"合成→推帧→等播完→发stop"由该设备常驻
    _speak_worker 逐条串行执行 → 旧话术必须说完、新话术排队不插队，
    同时 HTTP 不阻塞，8888 弹幕/导演/事件循环与 boss-say 不会被长文案拖住/超时。

    兼容旧语义：设备不在线仍回 delivered=false reason=device_offline / ws_closed，
    供 8888 侧决定是否把这条 reply 标 tts_* 错误。设备在线即视为"已接单"。
    """
    # ---- 1. 鉴权 ----
    expected_token = getattr(settings, "internal_token", "") or ""
    if not expected_token or not hmac.compare_digest(expected_token, x_internal_token or ""):
        log.warning("internal/speak bad token from %s", request.client.host if request.client else "?")
        return {"ok": False, "error": "bad_token"}, 401

    # ---- 2. 解析 body ----
    try:
        body = await request.json()
    except Exception:
        return {"ok": False, "error": "bad_json"}, 400

    mac = (body.get("mac") or "").strip().lower()
    text = (body.get("text") or "").strip()
    if not mac or not text:
        return {"ok": False, "error": "missing_mac_or_text"}, 400

    # ---- 3. 查 device（确认存在；未绑定设备不播）----
    dev = db.query(Device).filter(Device.mac == mac).first()
    if dev is None:
        return {"ok": False, "error": "unknown_device"}, 404

    # ---- 4. 查 active WebSocket ----
    info = device_manager.get(mac)
    if info is None:
        log.info("internal/speak: device %s offline (text=%d chars)", mac, len(text))
        return {"ok": True, "delivered": False, "reason": "device_offline"}
    if info.websocket.client_state == WebSocketState.DISCONNECTED:
        await device_manager.unregister(mac)
        return {"ok": True, "delivered": False, "reason": "ws_closed"}

    # ---- 5. 确保后台播音 worker 已起（幂等），投递任务立即返回 ----
    _speak_ensure_worker(info)
    job = {
        "mac": mac,
        "text": text,
        "voice": (body.get("voice") or "").strip() or None,
        "session_id": body.get("session_id"),
        "ref_msg_id": body.get("ref_msg_id"),
        "ip": request.client.host if request.client else None,
        # av69：播音来源。缺省 auto（AI 自动话术，可被暂停/关播掐断）；
        # 老板说/人工指挥传 src=manual（暂停时仍可播，仅下播后拦）。
        "src": (body.get("src") or "auto").strip() or "auto",
    }
    # 队列上限（av64s 抗事件风暴）：点赞/礼物/进人短时间狂刷时，不许排队无限膨胀
    # （否则几十条陈旧欢迎会在正在播的长话术后面连播很久）。只留最新 N 条待播：
    # 正在播的那条绝不打断，只把"还没开始播"的陈旧排队项从队首丢弃。
    _q: asyncio.Queue = info.speak_jobs
    while _q.qsize() >= _MAX_QUEUED_SPEAK:
        try:
            _q.get_nowait()  # 丢最旧一条排队项，为新话术腾位
        except Exception:
            break
    await _q.put(job)
    log.info("internal/speak: mac=%s QUEUED text=%d chars (queue=%d)",
             mac, len(text), _q.qsize())
    return {"ok": True, "delivered": True, "queued": True}


@router.get("/internal/online")
async def xiaozhi_internal_online(
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
    db: Session = Depends(get_db),
):
    """内部接口：列出当前所有在线设备 + 已绑定但当前离线的设备（排查用）

    2026-08-27 增强（参考 AI-XiaoPi DeviceManager.get_device_list）：
    - online_macs: 当前 WS 活跃
    - online: 每台详情（device_id/customer_id/connected_at/last_seen_at/online_seconds）
    - offline: 已绑定但 WS 未注册的（last_seen_at + offline_seconds）
    - 这两类信息合起来：一眼看出"设备没电/没连" vs "系统挂了"
    """
    expected_token = getattr(settings, "internal_token", "") or ""
    if not expected_token or not hmac.compare_digest(expected_token, x_internal_token or ""):
        return {"ok": False, "error": "bad_token"}, 401

    now = datetime.utcnow()
    online_list = []
    for info in device_manager.list():
        online_seconds = (now - info.connected_at).total_seconds()
        online_list.append({
            "mac": info.mac,
            "device_id": info.device_id,
            "customer_id": info.customer_id,
            "client_id": info.client_id,
            "connected_at": info.connected_at.isoformat() + "Z",
            "last_seen_at": info.last_seen_at.isoformat() + "Z",
            "online_seconds": int(online_seconds),
        })

    # 离线但已绑定的设备：Device.customer_id IS NOT NULL AND mac 不在 device_manager 里
    online_macs = {info.mac for info in device_manager.list()}
    offline_list = []
    try:
        rows = db.query(Device).filter(Device.customer_id.isnot(None)).all()
        for d in rows:
            if d.mac in online_macs:
                continue
            last_seen = d.last_seen_at
            if last_seen is None:
                offline_seconds = None
                last_seen_iso = None
            else:
                offline_seconds = int((now - last_seen).total_seconds())
                last_seen_iso = last_seen.isoformat() + "Z"
            offline_list.append({
                "mac": d.mac,
                "device_id": d.id,
                "customer_id": d.customer_id,
                "last_seen_at": last_seen_iso,
                "offline_seconds": offline_seconds,
            })
    except Exception as e:
        log.warning("/internal/online: query offline devices failed: %s", e)

    # 按 offline_seconds 倒序（最久没连的排前面）
    offline_list.sort(key=lambda x: x.get("offline_seconds") or 0, reverse=True)

    return {
        "ok": True,
        "online_macs": [info.mac for info in device_manager.list()],
        "online_count": len(online_list),
        "online": online_list,
        "offline_count": len(offline_list),
        "offline": offline_list,
        "server_time": now.isoformat() + "Z",
    }
