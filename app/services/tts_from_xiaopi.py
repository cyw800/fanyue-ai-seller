"""
TTS 算力代理。

设计：
1. 接收客户端发来的 TTS 请求（text + voice）
2. 在转发到上游 TTS 之前，预扣算力（按字符数估算）
3. 转发到 Edge TTS，生成 mp3 流
4. 按真实字符数计算实际扣减，差额退款
5. 返回 mp3 bytes 给客户端

依赖：edge-tts
"""
import io
from typing import Optional, Dict, Any, AsyncIterator

import edge_tts

from cloud.config import TTS_UPSTREAM_VOICE
from cloud.services import billing
from cloud.logger import get_logger

log = get_logger("tts_proxy")


class TTSProxyError(Exception):
    pass


async def synthesize(
    db,
    customer_id: int,
    device_id: Optional[str],
    text: str,
    voice: str = None,
    rate: str = "+0%",
    volume: str = "+0%",
    pitch: str = "+0Hz",
) -> bytes:
    """TTS 合成 + 计费。返回 mp3 bytes。"""
    if not text or not text.strip():
        raise TTSProxyError("text 不能为空")
    text = text.strip()
    voice = voice or TTS_UPSTREAM_VOICE
    chars = len(text)

    pre_cost = billing.estimate_tts_cost(db, customer_id, chars)
    billing.freeze(
        db, customer_id, device_id, pre_cost,
        note=f"TTS 预扣: {chars} 字",
        extra={"voice": voice, "chars": chars},
    )

    try:
        communicate = edge_tts.Communicate(
            text, voice=voice, rate=rate, volume=volume, pitch=pitch
        )
        buf = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
        audio_bytes = buf.getvalue()
        if not audio_bytes:
            raise TTSProxyError("上游 TTS 返回空")

        # 结算
        real_cost = billing.calc_tts_cost(db, customer_id, chars)
        result = billing.settle_from_frozen(
            db, customer_id, device_id,
            frozen_amount=pre_cost,
            real_amount=real_cost,
            type_="consume_tts",
            note=f"TTS 合成: {voice}",
            extra={"voice": voice, "chars": chars},
        )
        db.commit()
        log.info(
            f"TTS: customer={customer_id} chars={chars} consumed={real_cost} "
            f"refunded={result['refunded']}"
        )
        return audio_bytes
    except billing.InsufficientBalance as e:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        try:
            billing.unfreeze(db, customer_id, device_id, pre_cost, note=f"TTS 失败解冻: {e}")
            db.commit()
        except Exception:
            db.rollback()
        log.error(f"TTS 失败: {e}")
        raise TTSProxyError(str(e))


async def synthesize_stream(
    db,
    customer_id: int,
    device_id: Optional[str],
    text: str,
    voice: str = None,
    **kwargs,
) -> AsyncIterator[bytes]:
    """流式 TTS（返回音频块）。"""
    if not text or not text.strip():
        return
    text = text.strip()
    voice = voice or TTS_UPSTREAM_VOICE
    chars = len(text)

    pre_cost = billing.estimate_tts_cost(db, customer_id, chars)
    billing.freeze(
        db, customer_id, device_id, pre_cost,
        note=f"TTS 流式预扣: {chars} 字",
        extra={"voice": voice, "chars": chars, "stream": True},
    )

    try:
        communicate = edge_tts.Communicate(text, voice=voice, **kwargs)
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                yield chunk["data"]

        real_cost = billing.calc_tts_cost(db, customer_id, chars)
        billing.settle_from_frozen(
            db, customer_id, device_id,
            frozen_amount=pre_cost,
            real_amount=real_cost,
            type_="consume_tts",
            note=f"TTS 流式: {voice}",
            extra={"voice": voice, "chars": chars, "stream": True},
        )
        db.commit()
    except billing.InsufficientBalance:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        try:
            billing.unfreeze(db, customer_id, device_id, pre_cost, note=f"TTS 流式失败: {e}")
            db.commit()
        except Exception:
            db.rollback()
        log.error(f"TTS 流式失败: {e}")
        raise TTSProxyError(str(e))
