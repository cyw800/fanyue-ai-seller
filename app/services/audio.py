"""音频工具：opus 帧 ↔ PCM 互转、wav 头封装"""
from __future__ import annotations

import io
import struct
import wave
from typing import Iterable

# 容器内 pip install opuslib；底层依赖系统 libopus0
try:
    import opuslib  # type: ignore
    OPUSLIB_OK = True
except Exception:
    OPUSLIB_OK = False


def is_opus_available() -> bool:
    return OPUSLIB_OK


def decode_opus_to_pcm(opus_frames: Iterable[bytes], sample_rate: int = 16000, channels: int = 1) -> bytes:
    """把多段 opus 帧拼起来解码成 PCM 16bit little-endian 字节流。"""
    if not OPUSLIB_OK:
        raise RuntimeError("opuslib not available; install libopus0 + pip install opuslib")

    decoder = opuslib.Decoder(sample_rate, channels)
    pcm_buf = bytearray()
    for frame in opus_frames:
        if not frame:
            continue
        try:
            pcm = decoder.decode(frame, frame_size=960)  # 60ms@16k = 960 samples
            pcm_buf.extend(pcm)
        except Exception:
            # 跳过损坏帧，不打断整段
            continue
    return bytes(pcm_buf)


def encode_pcm_to_opus(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1,
                       frame_duration_ms: int = 60, bitrate: int = 64000) -> list[bytes]:
    """把一段 PCM 16bit 切成 60ms 一帧的 opus 帧列表。"""
    if not OPUSLIB_OK:
        raise RuntimeError("opuslib not available")

    encoder = opuslib.Encoder(sample_rate, channels, opuslib.APPLICATION_AUDIO)
    encoder.bitrate = bitrate

    samples_per_frame = sample_rate * frame_duration_ms // 1000
    bytes_per_frame = samples_per_frame * 2 * channels  # 16bit

    frames: list[bytes] = []
    for offset in range(0, len(pcm_bytes), bytes_per_frame):
        chunk = pcm_bytes[offset:offset + bytes_per_frame]
        if len(chunk) < bytes_per_frame:
            chunk = chunk + b"\x00" * (bytes_per_frame - len(chunk))
        frames.append(encoder.encode(chunk, samples_per_frame))
    return frames


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """把 PCM 16bit 包成 wav 字节（用于送到 STT 服务）"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm_bytes)
    return buf.getvalue()
