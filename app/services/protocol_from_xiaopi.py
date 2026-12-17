"""
xiaozhi 设备协议封装。

参考 78/xiaozhi-esp32-server 的协议。

握手流程：
1. 设备发起 WebSocket 连接，header 携带：
   - Device-Id: 16 位设备 ID
   - Client-Id: 32 位 client ID
   - Authorization: Bearer {hmac_token}
2. 服务端校验 token
3. 发送 hello 消息给设备
4. 设备进入正常消息流

消息类型（JSON）：
- hello: 握手
- listen: 设备请求监听（开始收音）
- abort: 中断当前 TTS 播放
- iot: IoT 设备描述
- server: 服务端消息（如 restart, emotion）

服务端发往设备的消息：
- hello: 回应握手
- tts: TTS 文本流（sentence start/end + content）
- stt: ASR 识别结果
- llm: LLM 响应（流式）
- emotion: 情绪（emoji）
- commands: 命令（如 reboot、ota）
"""
import json
import time
import uuid
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field
from enum import Enum

from cloud.services import auth as auth_svc
from cloud.logger import get_logger

log = get_logger("protocol")


class MessageType(str, Enum):
    HELLO = "hello"
    LISTEN = "listen"
    ABORT = "abort"
    IOT = "iot"
    SERVER = "server"
    TTS = "tts"
    STT = "stt"
    LLM = "llm"
    EMOTION = "emotion"
    COMMANDS = "commands"


@dataclass
class XZMessage:
    type: str
    session_id: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "type": self.type,
                "session_id": self.session_id,
                **self.payload,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str) -> "XZMessage":
        data = json.loads(raw)
        t = data.get("type", "unknown")
        sid = data.pop("session_id", "")
        return cls(type=t, session_id=sid, payload=data)


def build_hello(
    session_id: str,
    transport: str = "websocket",
    audio_params: Dict[str, Any] = None,
) -> XZMessage:
    """服务端 hello 消息。"""
    payload = {
        "transport": transport,
        "audio_params": audio_params or {
            "format": "opus",
            "sample_rate": 16000,
            "channels": 1,
            "frame_duration": 60,
        },
        "features": {
            "mcp": False,
            "voiceprint": False,
        },
    }
    return XZMessage(type="hello", session_id=session_id, payload=payload)


def build_tts_start(session_id: str, sentence_id: str) -> XZMessage:
    return XZMessage(type="tts", session_id=session_id, payload={
        "state": "start",
        "text": "",
        "sentence_id": sentence_id,
    })


def build_tts_sentence(session_id: str, sentence_id: str, text: str) -> XZMessage:
    return XZMessage(type="tts", session_id=session_id, payload={
        "state": "sentence_start",
        "text": text,
        "sentence_id": sentence_id,
    })


def build_tts_end(session_id: str, sentence_id: str) -> XZMessage:
    return XZMessage(type="tts", session_id=session_id, payload={
        "state": "stop",
        "text": "",
        "sentence_id": sentence_id,
    })


def build_stt(session_id: str, text: str) -> XZMessage:
    return XZMessage(type="stt", session_id=session_id, payload={
        "text": text,
    })


def build_emotion(session_id: str, emotion: str) -> XZMessage:
    return XZMessage(type="emotion", session_id=session_id, payload={
        "emotion": emotion,
    })


def build_server_restart(session_id: str) -> XZMessage:
    return XZMessage(type="server", session_id=session_id, payload={
        "action": "restart",
    })


def verify_handshake(headers: dict) -> Dict[str, Any]:
    """验证握手，返回 {ok, device_id, client_id, error}。"""
    device_id, client_id, token = auth_svc.parse_device_headers(headers)
    if not device_id:
        return {"ok": False, "error": "missing Device-Id header"}
    if not client_id:
        return {"ok": False, "error": "missing Client-Id header"}
    if not token:
        return {"ok": False, "error": "missing Authorization Bearer token"}
    if not auth_svc.verify_device_token(token, client_id, device_id):
        return {"ok": False, "error": "invalid or expired token"}
    return {"ok": True, "device_id": device_id, "client_id": client_id}
