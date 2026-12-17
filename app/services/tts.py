"""TTS（文字转语音）服务

统一入口：async synthesize_text(text, db) -> bytes（opus 帧流，设备可直接做 binary 帧回传）
provider 选路：按 priority 升序选第一个 enabled 的 TTSProvider
未配置时回退到 edge-tts 默认 voice（zh-CN-XiaoxiaoNeural，免 key）

实现：
- edge_tts：微软 edge 免费 tts（默认兜底，不需 key）
- openai_tts：OpenAI 兼容 /audio/speech（需 key）
- aliyun_tts：阿里云语音合成 REST（需 app_key + token）
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any

import aiohttp
from loguru import logger
from sqlalchemy.orm import Session

from app.models import TTSProvider

# edge-tts 是同步 API，但底层是 websockets 异步；
# 我们用 Communicate(...).save() 写到 BytesIO 即可
try:
    import edge_tts  # type: ignore
    EDGE_TTS_OK = True
except Exception:
    EDGE_TTS_OK = False


def pick_tts_provider(db: Session, device_id: int | None = None) -> TTSProvider | None:
    """按 priority 升序选第一个 enabled 的 TTSProvider。

    2026-08-30 起支持设备级自选：device.tts_provider_id 指向的 enabled provider 优先。
    """
    if device_id:
        try:
            from app.models import Device
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev and dev.tts_provider_id:
                p = db.query(TTSProvider).filter_by(
                    id=dev.tts_provider_id, enabled=True  # noqa: E712
                ).first()
                if p:
                    return p
        except Exception:
            pass
    return db.query(TTSProvider).filter(
        TTSProvider.enabled == True  # noqa: E712
    ).order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).first()


def _parse_extra(s: str | None) -> dict[str, Any]:
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        return {}


# ============================================================
# 兜底：edge-tts（不需 key）
# ============================================================

async def _synthesize_edge(text: str, voice: str = "zh-CN-XiaoxiaoNeural",
                           rate: str = "+0%", volume: str = "+0%") -> bytes:
    if not EDGE_TTS_OK:
        raise RuntimeError("edge-tts not installed")
    import io
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, volume=volume)
    buf = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    return buf.getvalue()


# ============================================================
# OpenAI 兼容 TTS
# ============================================================

async def _synthesize_openai_tts(provider: TTSProvider, text: str, voice_override: str | None = None) -> bytes:
    """OpenAI 兼容 /audio/speech（支持 SiliconFlow CosyVoice2 等）

    extra_config 字段：
      voice: 发音人（SiliconFlow 必须填 `model:voice`，如 `FunAudioLLM/CosyVoice2-0.5B:anna`）
      format: mp3 / opus / wav / pcm（默认 mp3）
      sample_rate: 8000/16000/24000/32000/44100（设备链路统一 16000）
      speed: 0.25~4.0（默认 1.0）
      stream: True/False（SiliconFlow 默认 streaming=true，必须显式 false 才拿到完整 mp3）

    voice_override: 调用方传入的 voice（覆盖 provider.extra_config.voice），用于设备级音色切换
    """
    import logging
    log = logging.getLogger(__name__)
    url = (provider.base_url or "https://api.openai.com").rstrip("/") + "/audio/speech"
    extra = _parse_extra(provider.extra_config)
    payload = {
        "model": provider.model_name or "tts-1",
        "input": text,
        "voice": voice_override or extra.get("voice", "alloy"),
        "response_format": extra.get("format", "mp3"),
    }
    # sample_rate / speed / stream：显式传给 SiliconFlow 等需要这些参数的兼容服务
    if "sample_rate" in extra:
        payload["sample_rate"] = int(extra["sample_rate"])
    if "speed" in extra:
        payload["speed"] = float(extra["speed"])
    if "stream" in extra:
        payload["stream"] = bool(extra["stream"])
    elif "siliconflow" in (provider.base_url or ""):
        # SiliconFlow 默认 stream=true，会拿到分块流；强制 false 拿到完整音频
        payload["stream"] = False
    headers = {"Authorization": f"Bearer {provider.api_key}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                body = await resp.text()
                log.error("tts.openai.http_fail: status=%s body=%s", resp.status, body[:300])
                raise RuntimeError(f"openai_tts HTTP {resp.status}: {body[:200]}")
            audio = await resp.read()
            log.info("tts.openai.ok: status=%s content_type=%s bytes=%d ctype=%s",
                     resp.status, resp.headers.get("Content-Type"), len(audio), resp.headers.get("Content-Length"))
            if not audio:
                log.error("tts.openai.empty: status=%s content_type=%s headers=%s",
                          resp.status, dict(resp.headers), resp.headers.get("Content-Length"))
                raise RuntimeError(f"openai_tts returned 0 bytes (status={resp.status}, ctype={resp.headers.get('Content-Type')})")
            return audio


# ============================================================
# 阿里云语音合成（短文本优先用 REST 长文本 TTS）
# ============================================================

async def _synthesize_aliyun_tts(provider: TTSProvider, text: str, voice_override: str | None = None) -> bytes:
    """阿里云语音合成 REST（短文本）

    extra_config 必填字段：app_key + token

    voice_override: 调用方传入的 voice（覆盖 extra_config.voice）
    """
    extra = _parse_extra(provider.extra_config)
    app_key = extra.get("app_key") or provider.api_key
    token = extra.get("token") or ""
    voice = voice_override or extra.get("voice", "xiaoyun")
    sample_rate = extra.get("sample_rate", 16000)
    format_type = extra.get("format", "wav")  # wav/mp3/pcm
    if not app_key or not token:
        raise RuntimeError("aliyun_tts requires app_key + token in extra_config")

    url = f"https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/tts?appkey={app_key}&text={requests_quote(text)}&voice={voice}&format={format_type}&sample_rate={sample_rate}"
    headers = {"X-NLS-Token": token}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, data=b"") as resp:
            if resp.status != 200:
                body = await resp.text()
                raise RuntimeError(f"aliyun_tts HTTP {resp.status}: {body[:200]}")
            return await resp.read()


def requests_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ============================================================
# 千问语音合成（阿里云百炼 DashScope，2026-09-21 新增）
# 接口：POST {base_url}/services/aigc/multimodal-generation/generation
#       （默认 base_url = https://dashscope.aliyuncs.com/api/v1）
# 鉴权：Authorization: Bearer <api_key>（DashScope API-KEY，sk- 开头）
# 模型：qwen3-tts-flash
# 请求：{"model":"qwen3-tts-flash","input":{"text":...,"voice":"Cherry",
#        "language_type":"Chinese"}}
# 响应：{"output":{"audio":{"url":"https://..."}}} —— 返回的是音频 URL，
#       需二次下载；实测为 WAV 24000Hz/16bit/mono（content-type audio/x-wav）。
# 注意：RESTful 老接口 /v1/audio/speech（OpenAI 兼容）对 qwen3-tts-flash 返回 404，
#       必须用上面的 multimodal-generation 端点。
# 注意：返回 WAV 的 RIFF/data size 字段可能是流式占位符（0x7fffffxx），真值以
#       实际下载字节数为准；下游 wave.readframes() 会自然截断到 EOF，无需特殊处理。
# ============================================================

async def _synthesize_qwen_tts(provider: TTSProvider, text: str, voice_override: str | None = None) -> bytes:
    """千问 TTS（DashScope）

    api_key 必填（provider.api_key 或 extra_config.api_key）
    voice_override: 调用方传入的 voice（覆盖 extra_config.voice），默认 Cherry
    返回音频字节（WAV），调用方 format 统一记 "wav"
    """
    extra = _parse_extra(provider.extra_config)
    api_key = provider.api_key or extra.get("api_key") or ""
    if not api_key:
        raise RuntimeError("qwen_tts requires api_key")

    base = (provider.base_url or "https://dashscope.aliyuncs.com/api/v1").rstrip("/")
    # 兼容 base_url 只写到 /api/v1 或写到完整路径两种写法
    if base.endswith("/generation"):
        url = base
    else:
        url = base + "/services/aigc/multimodal-generation/generation"

    model = provider.model_name or "qwen3-tts-flash"
    voice = voice_override or extra.get("voice") or "Cherry"
    payload = {
        "model": model,
        "input": {
            "text": text,
            "voice": voice,
            "language_type": extra.get("language_type", "Chinese"),
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, json=payload) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"qwen_tts HTTP {resp.status}: {body[:300]}")
            try:
                data = json.loads(body)
            except Exception as e:
                raise RuntimeError(f"qwen_tts bad json: {body[:200]} ({e})")

            # DashScope 出错时仍返回 200 + {"code":"...","message":"..."}
            code = data.get("code")
            if code:
                raise RuntimeError(f"qwen_tts error code={code}: {str(data.get('message'))[:200]}")

            audio_obj = (data.get("output") or {}).get("audio") or {}
            audio_url = audio_obj.get("url")
            if not audio_url:
                raise RuntimeError(f"qwen_tts no audio url: {body[:300]}")

        # 二次下载音频（DashScope 返回的是 24h 有效的临时 URL）
        async with session.get(audio_url) as aresp:
            if aresp.status != 200:
                raise RuntimeError(f"qwen_tts audio download HTTP {aresp.status}")
            audio = await aresp.read()
    if not audio:
        raise RuntimeError("qwen_tts returned 0 bytes")
    logger.info("tts.qwen.ok: model={} voice={} bytes={}", model, voice, len(audio))
    return audio


# ============================================================
# 豆包语音合成 2.0（火山引擎，2026-08-29 新增）
# 接口：POST {base_url}（HTTP Chunked 单向流式，默认
#       https://openspeech.bytedance.com/api/v3/tts/unidirectional）
# 鉴权：新版控制台 X-Api-Key（UUID 格式）+ X-Api-Resource-Id: seed-tts-2.0
# 音色：2.0 音色全是 *_uranus_bigtts / saturn_* 系列（1.0 是 *_moon_bigtts）
# 响应：chunked JSON 行流 {"code":0,"data":"<base64>"}，base64 拼接即音频
# ============================================================

async def _synthesize_doubao_tts(provider: TTSProvider, text: str, voice_override: str | None = None) -> bytes:
    extra = _parse_extra(provider.extra_config)
    url = (provider.base_url or "https://openspeech.bytedance.com/api/v3/tts/unidirectional").rstrip("/")
    headers = {
        "X-Api-Key": provider.api_key or "",
        "X-Api-Resource-Id": extra.get("resource_id", "seed-tts-2.0"),
        "Content-Type": "application/json",
    }
    payload = {
        "user": {"uid": "fanyue-ai-seller"},
        "req_params": {
            "text": text,
            "speaker": voice_override or extra.get("voice") or provider.model_name or "zh_female_xiaohe_uranus_bigtts",
            "audio_params": {
                "format": extra.get("format", "mp3"),
                "sample_rate": int(extra.get("sample_rate", 16000)),
            },
        },
    }
    timeout = aiohttp.ClientTimeout(total=90)
    audio = b""
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                body = await resp.text()
                logger.error("tts.doubao.http_fail: status=%s body=%s", resp.status, body[:300])
                raise RuntimeError(f"doubao_tts HTTP {resp.status}: {body[:200]}")
            # chunked JSON 行流：{"code":0,"data":"<base64>"} / 结束帧 {"code":20000000,"message":"OK"}
            buffer = b""
            async for chunk in resp.content.iter_any():
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    code = d.get("code")
                    if code == 0 and d.get("data"):
                        audio += base64.b64decode(d["data"])
                    elif code not in (0, 20000000):
                        msg = str(d)[:300]
                        logger.error("tts.doubao.api_err: {}", msg)
                        raise RuntimeError(f"doubao_tts error: {msg}")
    if not audio:
        raise RuntimeError("doubao_tts returned 0 bytes")
    return audio


# ============================================================
# 统一入口：返回 MP3/WAV 字节（需要上层再 encode 成 opus 帧）
# ============================================================

async def synthesize_text(text: str, db: Session | None = None,
                          voice: str | None = None,
                          device_id: int | None = None) -> tuple[bytes, str]:
    """text -> (audio_bytes, format)
    format: "mp3" / "wav" / "pcm"
    - voice: 可选覆盖 provider 默认 voice（设备级/角色级音色切换）
    - device_id（2026-08-30+）：优先用 device.tts_provider_id 选路
    失败抛 RuntimeError
    """
    if not text.strip():
        raise RuntimeError("empty text")

    provider = pick_tts_provider(db, device_id=device_id) if db is not None else None

    # 兜底：edge-tts
    if provider is None:
        if not EDGE_TTS_OK:
            raise RuntimeError("no TTS provider configured and edge-tts not installed")
        v = _to_edge_voice(voice) or "zh-CN-XiaoxiaoNeural"
        mp3 = await _synthesize_edge(text, voice=v)
        return mp3, "mp3"

    # av112：选定 provider 失败时依次降级到备用通道，避免单一通道故障导致「没声音」。
    #   2026-09-18 豆包账号资源包授权被撤（HTTP 403 code=45000030），
    #   因原逻辑「找到 enabled 就返回、异常直接抛」，备用通道形同虚设 → 直播间全程无声。
    chain = _build_provider_chain(db, provider)
    last_err: Exception | None = None
    for idx, prov in enumerate(chain):
        # av113：硬拒绝（403/401/资源未授权）的通道直接短路，别让每句话都白等一轮超时。
        #   实测豆包 403 那次合成耗时 27.1s（直播场景不可接受），第二次仅 1.8s。
        if idx > 0 and _chan_in_cooldown(prov.provider_kind):
            logger.warning("tts.chain.skip kind={} reason=cooldown", prov.provider_kind)
            continue
        try:
            audio, fmt = await _synthesize_with_provider(prov, text, voice)
            if idx > 0:
                logger.warning("tts.fallback.used kind={} name={} after={} attempts",
                               prov.provider_kind, prov.name, idx)
            return audio, fmt
        except Exception as e:
            last_err = e
            if _is_hard_reject(e):
                _chan_mark_cooldown(prov.provider_kind, str(e))
            logger.error("tts.provider.failed kind={} name={} idx={} err={}",
                         prov.provider_kind, prov.name, idx, str(e)[:200])

    # 全部通道都进冷却（或都失败）→ 解开冷却再给最后一搏，避免彻底无声。
    raise RuntimeError(f"all TTS providers failed, last error: {last_err}")


def _is_hard_reject(err: Exception) -> bool:
    """判断是否「确定性拒绝」——这类错误重试无意义，应直接短路该通道。

    典型：账号资源包被撤/到期 → HTTP 403 code=45000030 requested resource not granted。
    """
    s = str(err)
    for k in ("403", "401", "45000030", "not granted", "not authorized",
              "Unauthorized", "Forbidden", "invalid api key", "InvalidApiKey"):
        if k in s:
            return True
    return False


# 通道冷却表：provider_kind -> 冷却截止时间戳（monotonic）
_CHAN_COOLDOWN: dict[str, float] = {}
_CHAN_COOLDOWN_SEC = 600.0   # 10 分钟；期间跳过该通道，失败一次即让直播恢复有声


def _chan_mark_cooldown(kind: str, reason: str = "") -> None:
    import time as _t
    _CHAN_COOLDOWN[kind] = _t.monotonic() + _CHAN_COOLDOWN_SEC
    logger.warning("tts.chan.cooldown kind={} sec={} reason={}",
                   kind, int(_CHAN_COOLDOWN_SEC), reason[:160])


def _chan_in_cooldown(kind: str) -> bool:
    import time as _t
    until = _CHAN_COOLDOWN.get(kind)
    if until is None:
        return False
    if _t.monotonic() >= until:
        _CHAN_COOLDOWN.pop(kind, None)
        logger.info("tts.chan.cooldown_expired kind={}", kind)
        return False
    return True


def _to_edge_voice(voice: str | None) -> str | None:
    """豆包音色名 -> edge-tts 音色名映射（降级时用）。

    豆包用 zh_female_xxx_uranus_bigtts，edge 用 zh-CN-XxxNeural，两者不通用。
    映射不上时返回 None，交回默认音色。
    """
    if not voice:
        return None
    v = voice.strip()
    if v.startswith("zh-CN-") or v.startswith("zh-TW-") or v.startswith("zh-HK-"):
        return v  # 已经是 edge 音色名
    table = {
        "zh_female_xiaohe": "zh-CN-XiaoxiaoNeural",
        "zh_female_kefunvsheng": "zh-CN-XiaoxiaoNeural",
        "zh_female_wanwanxiaohe": "zh-CN-XiaoxiaoNeural",
        "zh_female_shuangkuaisisi": "zh-CN-XiaoyiNeural",
        "zh_male_wennuanahu": "zh-CN-YunxiNeural",
        "zh_male_shaonianzixin": "zh-CN-YunxiNeural",
        "zh_male_beijingxiaoye": "zh-CN-YunjianNeural",
    }
    for k, ev in table.items():
        if v.startswith(k):
            return ev
    return None


async def _synthesize_with_provider(provider, text: str, voice: str | None):
    """按 provider_kind 分发��成，返回 (audio_bytes, format)。

    av112：跨通道降级时音色名不通用（豆包 zh_female_*_uranus_bigtts vs edge zh-CN-*Neural），
    edge 分支单独做一次映射，避免降级后传入非法音色名再次报错。
    """
    extra = _parse_extra(provider.extra_config)
    fmt = extra.get("format", "mp3")

    # voice 优先级：调用方传入 > provider.extra_config.voice
    effective_voice = voice or extra.get("voice")

    if provider.provider_kind == "edge_tts":
        # 调用方��色可能是豆包名 → 映射成 edge 名；映射不到就用 edge 默认
        v = _to_edge_voice(effective_voice) or "zh-CN-XiaoxiaoNeural"
        rate = extra.get("rate", "+0%")
        volume = extra.get("volume", "+0%")
        return await _synthesize_edge(text, voice=v, rate=rate, volume=volume), "mp3"

    if provider.provider_kind == "openai_tts":
        return await _synthesize_openai_tts(provider, text, voice_override=effective_voice), fmt

    if provider.provider_kind == "aliyun_tts":
        # 阿里云 TTS 也支持 voice override
        return await _synthesize_aliyun_tts(provider, text, voice_override=effective_voice), extra.get("format", "wav")

    if provider.provider_kind == "doubao_tts":
        return await _synthesize_doubao_tts(provider, text, voice_override=effective_voice), extra.get("format", "mp3")

    if provider.provider_kind == "qwen_tts":
        # 千问 TTS 返回 WAV（24000Hz/16bit/mono），格式固定 "wav"
        return await _synthesize_qwen_tts(provider, text, voice_override=effective_voice), "wav"

    # 兜底 edge
    return await _synthesize_edge(text), "mp3"


def _build_provider_chain(db: Session | None, first) -> list:
    """首选 provider + 其余 enabled provider（按 priority）+ 最终 edge-tts 兜底。

    edge-tts 不依赖任何第三方账号，作为链路末端保底；同一 kind 不重复加入。
    """
    chain = [first]
    seen_kinds = {first.provider_kind}
    if db is not None:
        try:
            from app.models import TTSProvider
            rest = (db.query(TTSProvider)
                    .filter(TTSProvider.enabled == True)  # noqa: E712
                    .order_by(TTSProvider.priority.asc(), TTSProvider.id.asc())
                    .all())
            for p in rest:
                if p.id == first.id or p.provider_kind in seen_kinds:
                    continue
                chain.append(p)
                seen_kinds.add(p.provider_kind)
        except Exception as e:
            logger.warning("tts.chain.build_failed: %s", e)
    # 末端保底：edge-tts（免费、无账号依赖）
    if EDGE_TTS_OK and "edge_tts" not in seen_kinds:
        class _EdgeStub:
            provider_kind = "edge_tts"
            name = "edge-tts(fallback)"
            extra_config = None
        chain.append(_EdgeStub())
    return chain


# ============================================================
# 设备端友好格式：转成 opus 帧流
# ============================================================

async def synthesize_opus_frames(text: str, db: Session | None = None,
                                 target_sample_rate: int = 16000,
                                 voice: str | None = None,
                                 device_id: int | None = None) -> list[bytes]:
    """text -> 多帧 opus 字节（直接可作 WS binary 帧发送）

    - voice: 可选覆盖 provider 默认 voice（用于角色切换 / 不同客户不同音色）
    - device_id（2026-08-30+）：优先按设备自选 TTS provider 选路
    - 如果底层 provider 是 wav/pcm，会用 opuslib 重编码；
    - 如果底层是 mp3，先用 ffmpeg 解（容器内会装 ffmpeg），
    - 如果没有 ffmpeg，则尝试直接作为 bytes 让 edge-tts 跳过重编码。
    """
    t0 = time.time()

    # av111：纯空白文本直接返回空帧列表，不抛异常。
    #   上游切句已尽量不产空白，但 admin/client 的试听接口也可能传空串；
    #   抛 RuntimeError 会让整条 pipeline 打 Traceback，而「没东西可念」本身
    #   并不是错误 -- 静默返回 [] 让调用方自然跳过即可。
    if not (text or "").strip():
        logger.info("tts.synthesize.skip_blank text_len={} device_id={}",
                    len(text or ""), device_id)
        return []

    logger.info("tts.synthesize.start text_len={} voice={} device_id={}", len(text or ""), voice, device_id)
    try:
        from app.services.audio import encode_pcm_to_opus, is_opus_available

        if not is_opus_available():
            raise RuntimeError("opuslib unavailable; cannot encode to opus")

        audio_bytes, fmt = await synthesize_text(text, db, voice=voice, device_id=device_id)

        if fmt == "pcm":
            pcm = audio_bytes
        elif fmt == "wav":
            # 剥 wav 头
            from app.services.audio import pcm_to_wav  # noqa: F401
            import io, wave
            with wave.open(io.BytesIO(audio_bytes), "rb") as w:
                sr = w.getframerate()
                ch = w.getnchannels()
                pcm = w.readframes(w.getnframes())
            # 如果 wav 采样率 != 目标，简单重采样（最近邻），精度要求不高
            if sr != target_sample_rate:
                pcm = _resample_pcm(pcm, sr, target_sample_rate, ch)
            if ch != 1:
                pcm = _to_mono(pcm, ch)
        elif fmt == "mp3":
            # 用 ffmpeg 转 wav 再剥头
            pcm = await _mp3_to_pcm_via_ffmpeg(audio_bytes, target_sample_rate)
        else:
            raise RuntimeError(f"unsupported audio format: {fmt}")

        frames = encode_pcm_to_opus(pcm, sample_rate=target_sample_rate, channels=1)
        logger.info("tts.synthesize.done frames={} elapsed_ms={}",
                    len(frames), int((time.time() - t0) * 1000))
        return frames
    except Exception as e:
        logger.error("tts.synthesize.failed elapsed_ms={} err={}",
                     int((time.time() - t0) * 1000), e)
        raise


async def _mp3_to_pcm_via_ffmpeg(mp3_bytes: bytes, target_sample_rate: int) -> bytes:
    """调 ffmpeg 把 mp3 转 raw pcm 16k/16bit/mono；无 ffmpeg 抛错"""
    import asyncio
    import logging
    log = logging.getLogger(__name__)
    if not mp3_bytes or len(mp3_bytes) < 32:
        log.warning("tts.mp3.empty: got %d bytes, ffmpeg would fail", len(mp3_bytes or b""))
        raise RuntimeError(f"empty mp3 ({len(mp3_bytes or b'')} bytes)")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ac", "1", "-ar", str(target_sample_rate),
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(mp3_bytes)
    if proc.returncode != 0:
        log.error("tts.ffmpeg.fail: returncode=%s mp3_bytes=%d err=%s",
                  proc.returncode, len(mp3_bytes), err.decode("utf-8", "replace")[-500:])
        raise RuntimeError(f"ffmpeg convert failed: rc={proc.returncode} err={err.decode('utf-8', 'replace')[-200:]}")
    return out


def _to_mono(pcm: bytes, channels: int) -> bytes:
    if channels == 1:
        return pcm
    import array
    samples = array.array("h", pcm)
    mono = array.array("h", samples[0::channels])
    return mono.tobytes()


def _resample_pcm(pcm: bytes, src_rate: int, dst_rate: int, channels: int) -> bytes:
    """简单线性重采样（精度差但够用）"""
    if src_rate == dst_rate:
        return pcm
    import array
    samples = array.array("h", pcm)
    n = len(samples)
    new_n = int(n * dst_rate / src_rate)
    out = array.array("h", [0] * new_n)
    for i in range(new_n):
        src_idx = int(i * src_rate / dst_rate)
        if src_idx >= n:
            src_idx = n - 1
        out[i] = samples[src_idx]
    return out.tobytes()
