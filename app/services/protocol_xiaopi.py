"""
xiaopi 风格的 xiaozhi 协议帧封装（dataclass 化）。

xiaopi 的 cloud/services/protocol.py 把所有帧（hello / tts / stt / llm / emotion / abort）封装成
dataclass，统一字段名和构造方式。这里按相同思路给凡越做一份，但不强制使用 —
老的 xiaozhi_compat.py 里仍然用 dict，**两套可以共存**，新代码优先用本文件。

参考：
- xiaopi/cloud/services/protocol.py
- xiaozhi 协议（https://github.com/78/xiaozhi-esp32/blob/main/protocol/Protocol.md）

后台不动原则：本文件只提供"语音对话"相关帧的 dataclass 构造工具，
不影响 routers/admin.py / routers/client.py / models / templates / SQLite。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Optional, List, Dict, Any


class MsgType(str, Enum):
    """xiaozhi 协议消息类型（按 xiaopi 风格枚举化）"""
    HELLO = "hello"
    GOODBYE = "goodbye"
    LISTEN_START = "listen"
    LISTEN_STOP = "listen_stop"
    ABORT = "abort"
    STT = "stt"
    LLM = "llm"
    TTS_START = "tts"
    TTS_STOP = "tts_stop"
    TTS_SENTENCE_START = "tts_sentence_start"
    TTS_SENTENCE_END = "tts_sentence_end"
    EMOTION = "emotion"
    IOT = "iot"
    ERROR = "error"


@dataclass
class HelloFrame:
    """服务端收到设备 hello 后的响应帧"""
    type: str = MsgType.HELLO.value
    transport: str = "websocket"
    audio_params: dict = field(default_factory=lambda: {
        "format": "opus",
        "sample_rate": 16000,
        "channels": 1,
        "frame_duration": 60,
    })
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


@dataclass
class ListenStateFrame:
    """listen 状态帧（started / stopped）"""
    state: str = "started"  # started | stopped
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    type: str = MsgType.LISTEN_START.value  # 在实例化时由 state 决定
    mode: str = "manual"  # manual | auto | realtime

    def __post_init__(self):
        if self.state == "started":
            self.type = MsgType.LISTEN_START.value
        else:
            self.type = "listen_stop"  # 设备协议里 stop 是单独 type

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


@dataclass
class STTFrame:
    """语音转文字结果帧（推给设备，让屏幕显示）"""
    type: str = MsgType.STT.value
    text: str = ""
    session_id: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


@dataclass
class EmotionFrame:
    """情绪 / 表情帧"""
    type: str = MsgType.EMOTION.value
    emotion: str = "neutral"  # neutral | happy | sad | angry | surprised | sleepy

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


@dataclass
class ErrorFrame:
    """错误帧（统一错误码）"""
    type: str = MsgType.ERROR.value
    code: str = "internal_error"  # upstream_error / upstream_timeout / insufficient_balance / internal_error
    message: str = ""
    session_id: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


# ---- 辅助：快速构造帧的 dict（兼容旧代码） ----

def hello_dict(session_id: str | None = None) -> dict:
    """构造 hello 帧 dict（兼容旧 dict 风格）"""
    h = HelloFrame(session_id=session_id or str(uuid.uuid4()))
    return asdict(h)


def listen_state_dict(state: str = "started", session_id: str | None = None, mode: str = "manual") -> dict:
    """构造 listen 状态帧 dict"""
    f = ListenStateFrame(state=state, session_id=session_id or str(uuid.uuid4()), mode=mode)
    return asdict(f)


def error_dict(code: str, message: str, session_id: str = "") -> dict:
    """构造错误帧 dict（统一错误码）"""
    e = ErrorFrame(code=code, message=message, session_id=session_id)
    return asdict(e)
