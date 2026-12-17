"""STT（语音转文字）服务

统一入口：transcribe(pcm_bytes, sample_rate, db) -> str
provider 选路：按 priority 升序选第一个 enabled 的 STTProvider
未配置时回退到 mock（返回空字符串，不让设备哑掉）

实现：
- aliyun_asr：阿里云一句话识别 REST（NLS Token + 发送 wav）
- openai_whisper：OpenAI 兼容 whisper API
- qwen_asr_chat：阿里云百炼 qwen3-asr-flash（OpenAI 兼容 chat/completions + input_audio）
- mock：返回空串
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.models import STTProvider


def pick_stt_provider(db: Session, device_id: int | None = None) -> STTProvider | None:
    """按 priority 升序选第一个 enabled 的 STTProvider。

    2026-08-30 起支持设备级自选：device.stt_provider_id 指向的 enabled provider 优先。
    """
    if device_id:
        try:
            from app.models import Device
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev and dev.stt_provider_id:
                p = db.query(STTProvider).filter_by(
                    id=dev.stt_provider_id, enabled=True  # noqa: E712
                ).first()
                if p:
                    return p
        except Exception:
            pass
    return db.query(STTProvider).filter(
        STTProvider.enabled == True  # noqa: E712
    ).order_by(STTProvider.priority.asc(), STTProvider.id.asc()).first()


def pick_stt_model_name(provider: STTProvider, device_id: int | None = None) -> str | None:
    """设备级自选 model 覆盖 provider 默认"""
    if device_id and provider:
        try:
            from app.models import Device
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev and dev.stt_model and dev.stt_provider_id == provider.id:
                return dev.stt_model.strip()
        except Exception:
            pass
    return provider.model_name if provider else None


def _parse_extra(s: str | None) -> dict[str, Any]:
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        return {}


# ============================================================
# 各 provider 实现
# ============================================================

def _do_aliyun_asr(provider: STTProvider, wav_bytes: bytes, sample_rate: int) -> str:
    """阿里云一句话识别（REST 短语音）

    extra_config 必填字段：
      app_key: 你的 appkey
      token:   NLS token（每 24h 换一次，长期可让前端缓存或后端定时刷新）
    """
    extra = _parse_extra(provider.extra_config)
    app_key = extra.get("app_key") or provider.api_key
    token = extra.get("token") or ""

    if not app_key or not token:
        raise RuntimeError("aliyun_asr requires app_key + token in extra_config")

    url = f"https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/asr?appkey={app_key}&format=wav&sample_rate={sample_rate}&enable_punctuation_prediction=true&enable_inverse_text_normalization=true"
    headers = {
        "X-NLS-Token": token,
        "Content-Type": "application/octet-stream",
    }
    resp = requests.post(url, headers=headers, data=wav_bytes, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"aliyun_asr HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    # 失败时 status="STATUS_FAILED"
    if data.get("status") != 20000000:
        raise RuntimeError(f"aliyun_asr status={data.get('status')} message={data.get('message')}")
    result = data.get("result", "")
    # 阿里云返回有 sentence 子对象也可能直接是字符串
    if isinstance(result, list):
        result = "".join(s.get("text", "") for s in result)
    return (result or "").strip()


def _do_openai_whisper(provider: STTProvider, wav_bytes: bytes, sample_rate: int) -> str:
    """OpenAI 兼容 whisper API（whisper-1 / compatible models）"""
    url = (provider.base_url or "https://api.openai.com").rstrip("/") + "/audio/transcriptions"
    headers = {"Authorization": f"Bearer {provider.api_key}"}
    files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
    data = {"model": provider.model_name or "whisper-1", "response_format": "json"}
    if provider.model_name and "language" not in data:
        data["language"] = "zh"
    resp = requests.post(url, headers=headers, files=files, data=data, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"openai_whisper HTTP {resp.status_code}: {resp.text[:200]}")
    return (resp.json().get("text") or "").strip()


def _do_qwen_asr_chat(provider: STTProvider, wav_bytes: bytes, sample_rate: int) -> str:
    """阿里云百炼 qwen3-asr-flash（OpenAI 兼容 chat/completions + input_audio）

    base_url 例：https://dashscope.aliyuncs.com/compatible-mode/v1
    model_name 例：qwen3-asr-flash
    """
    url = (provider.base_url or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/") + "/chat/completions"
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    payload = {
        "model": provider.model_name or "qwen3-asr-flash",
        "messages": [{
            "role": "user",
            "content": [{
                "type": "input_audio",
                "input_audio": {"data": f"data:audio/wav;base64,{b64}", "format": "wav"},
            }],
        }],
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {provider.api_key}", "Content-Type": "application/json"}
    resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"qwen_asr HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    try:
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        raise RuntimeError(f"qwen_asr bad response: {e!r} body={resp.text[:200]}")
    return text


# ============================================================
# 统一入口
# ============================================================

def transcribe(pcm_bytes: bytes, sample_rate: int = 16000, db: Session | None = None,
               device_id: int | None = None) -> str:
    """pcm 16bit 字节流 -> 文字

    pcm_bytes 必须是 raw PCM（little-endian 16bit 单声道）。
    device_id（2026-08-30+）：传入后优先用 device.stt_provider_id 选路 + device.stt_model 覆盖 model_name。
    """
    from app.services.audio import pcm_to_wav

    wav_bytes = pcm_to_wav(pcm_bytes, sample_rate=sample_rate, channels=1)

    if db is None:
        return ""

    provider = pick_stt_provider(db, device_id=device_id)
    if provider is None:
        # 没配 STT provider：原样返回空串
        return ""

    # 设备级 model 覆盖
    effective_model = pick_stt_model_name(provider, device_id=device_id)
    if effective_model and effective_model != provider.model_name:
        # 临时换 model_name（不持久化）
        original_model = provider.model_name
        provider.model_name = effective_model
        try:
            return _dispatch_stt(provider, wav_bytes, sample_rate)
        finally:
            provider.model_name = original_model
    return _dispatch_stt(provider, wav_bytes, sample_rate)


def _dispatch_stt(provider: STTProvider, wav_bytes: bytes, sample_rate: int) -> str:
    try:
        if provider.provider_kind == "aliyun_asr":
            return _do_aliyun_asr(provider, wav_bytes, sample_rate)
        if provider.provider_kind == "openai_whisper":
            return _do_openai_whisper(provider, wav_bytes, sample_rate)
        if provider.provider_kind == "qwen_asr_chat":
            return _do_qwen_asr_chat(provider, wav_bytes, sample_rate)
        # 未知类型兜底
        return ""
    except Exception as e:
        # STT 失败：返回空串（不抛，让上层处理）
        return f"[STT 错误:{provider.name}] {e}"[:200]
