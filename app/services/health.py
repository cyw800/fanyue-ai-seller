"""
健康监控服务：检查所有 LLM/STT/TTS provider 是否可用，记录告警
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from dataclasses import dataclass, field

import requests
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.models import (
    LLMProvider, STTProvider, TTSProvider, LLMOrder, Device,
)


@dataclass
class HealthCheckResult:
    provider_id: int
    provider_name: str
    provider_type: str  # llm/stt/tts
    ok: bool
    latency_ms: int
    error: str | None = None
    checked_at: datetime = field(default_factory=datetime.utcnow)


def check_llm_provider(provider: LLMProvider, timeout: int = 15) -> HealthCheckResult:
    """用最简单的请求检查 LLM provider"""
    start = time.time()
    try:
        url = provider.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": provider.model_name,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 5,
            "stream": False,
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        latency = int((time.time() - start) * 1000)
        if resp.status_code == 200:
            return HealthCheckResult(
                provider_id=provider.id,
                provider_name=provider.name,
                provider_type="llm",
                ok=True,
                latency_ms=latency,
            )
        return HealthCheckResult(
            provider_id=provider.id,
            provider_name=provider.name,
            provider_type="llm",
            ok=False,
            latency_ms=latency,
            error=f"HTTP {resp.status_code}: {resp.text[:200]}",
        )
    except Exception as e:
        latency = int((time.time() - start) * 1000)
        return HealthCheckResult(
            provider_id=provider.id,
            provider_name=provider.name,
            provider_type="llm",
            ok=False,
            latency_ms=latency,
            error=str(e)[:200],
        )


def check_tts_provider(provider: TTSProvider, timeout: int = 15) -> HealthCheckResult:
    """检查 TTS provider（用一段简短文本测）"""
    start = time.time()
    try:
        extra = json.loads(provider.extra_config or "{}")
        if provider.provider_kind == "edge_tts":
            # edge-tts 是 SDK 直连，不便快速 health check — 跳过网络检查
            return HealthCheckResult(
                provider_id=provider.id,
                provider_name=provider.name,
                provider_type="tts",
                ok=True,
                latency_ms=0,
            )
        if provider.provider_kind == "openai_tts":
            url = provider.base_url.rstrip("/") + "/audio/speech"
            headers = {
                "Authorization": f"Bearer {provider.api_key}",
                "Content-Type": "application/json",
            }
            voice = extra.get("voice", "alloy")
            model_name = extra.get("model_name") or provider.model_name or "tts-1"
            payload = {
                "model": model_name,
                "input": "测试",
                "voice": voice,
                "response_format": extra.get("format", "mp3"),
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
            latency = int((time.time() - start) * 1000)
            if resp.status_code == 200:
                return HealthCheckResult(
                    provider_id=provider.id, provider_name=provider.name,
                    provider_type="tts", ok=True, latency_ms=latency,
                )
            return HealthCheckResult(
                provider_id=provider.id, provider_name=provider.name,
                provider_type="tts", ok=False, latency_ms=latency,
                error=f"HTTP {resp.status_code}: {resp.text[:200]}",
            )
        return HealthCheckResult(
            provider_id=provider.id, provider_name=provider.name,
            provider_type="tts", ok=True, latency_ms=0,
            error="unknown provider_kind, skipped",
        )
    except Exception as e:
        latency = int((time.time() - start) * 1000)
        return HealthCheckResult(
            provider_id=provider.id, provider_name=provider.name,
            provider_type="tts", ok=False, latency_ms=latency,
            error=str(e)[:200],
        )


def check_stt_provider(provider: STTProvider, timeout: int = 15) -> HealthCheckResult:
    """检查 STT provider（无音频可发，只校验连通性 / models 列表）"""
    start = time.time()
    try:
        url = provider.base_url.rstrip("/") + "/models"
        headers = {"Authorization": f"Bearer {provider.api_key}"}
        resp = requests.get(url, headers=headers, timeout=timeout)
        latency = int((time.time() - start) * 1000)
        if resp.status_code == 200:
            return HealthCheckResult(
                provider_id=provider.id, provider_name=provider.name,
                provider_type="stt", ok=True, latency_ms=latency,
            )
        return HealthCheckResult(
            provider_id=provider.id, provider_name=provider.name,
            provider_type="stt", ok=False, latency_ms=latency,
            error=f"HTTP {resp.status_code}: {resp.text[:200]}",
        )
    except Exception as e:
        latency = int((time.time() - start) * 1000)
        return HealthCheckResult(
            provider_id=provider.id, provider_name=provider.name,
            provider_type="stt", ok=False, latency_ms=latency,
            error=str(e)[:200],
        )


def run_all_checks(db: Session) -> list[HealthCheckResult]:
    """遍历所有 enabled provider 跑一遍健康检查（线程池并发，不阻塞 event loop）"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    tasks = []
    for p in db.query(LLMProvider).filter_by(enabled=True).all():
        tasks.append(("llm", p))
    for p in db.query(TTSProvider).filter_by(enabled=True).all():
        tasks.append(("tts", p))
    for p in db.query(STTProvider).filter_by(enabled=True).all():
        tasks.append(("stt", p))
    if not tasks:
        return []
    # db 是 Session，不是线程安全的 — 拷贝各 provider 字段到 dict，断开 Session 引用
    serial = []
    for kind, p in tasks:
        if kind == "llm":
            serial.append(("llm", _provider_to_dict(p)))
        elif kind == "tts":
            serial.append(("tts", _tts_to_dict(p)))
        else:
            serial.append(("stt", _stt_to_dict(p)))
    results: list[HealthCheckResult] = []
    with ThreadPoolExecutor(max_workers=min(8, len(serial))) as pool:
        futs = {pool.submit(_check_one, kind, data): (kind, data) for kind, data in serial}
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as e:
                kind, data = futs[fut]
                results.append(HealthCheckResult(
                    provider_id=data["id"],
                    provider_name=data["name"],
                    provider_type=kind,
                    ok=False,
                    latency_ms=0,
                    error=f"check crashed: {e!r}"[:200],
                ))
    return results


def _provider_to_dict(p: LLMProvider) -> dict:
    return {
        "id": p.id, "name": p.name,
        "base_url": p.base_url, "api_key": p.api_key,
        "model_name": p.model_name,
    }


def _tts_to_dict(p: TTSProvider) -> dict:
    return {
        "id": p.id, "name": p.name,
        "base_url": p.base_url, "api_key": p.api_key,
        "model_name": p.model_name, "provider_kind": p.provider_kind,
        "extra_config": p.extra_config,
    }


def _stt_to_dict(p: STTProvider) -> dict:
    return {
        "id": p.id, "name": p.name,
        "base_url": p.base_url, "api_key": p.api_key,
    }


def _check_one(kind: str, data: dict) -> HealthCheckResult:
    """从 dict 重建临时 provider 对象，调对应 check_* — 不依赖 db session"""
    if kind == "llm":
        p = LLMProvider(**data)
        return check_llm_provider(p)
    if kind == "tts":
        p = TTSProvider(**data)
        return check_tts_provider(p)
    p = STTProvider(**data)
    return check_stt_provider(p)


def get_usage_summary(db: Session, days: int = 7) -> dict:
    """最近 N 天的用量统计"""
    since = datetime.utcnow() - timedelta(days=days)
    # 总订单数 / 总 token / 总金额
    row = db.query(
        func.count(LLMOrder.id).label("order_count"),
        func.coalesce(func.sum(LLMOrder.total_tokens), 0).label("total_tokens"),
        func.coalesce(func.sum(LLMOrder.amount_cents), 0).label("total_amount"),
    ).filter(LLMOrder.created_at >= since).first()

    # 按模型分组
    by_model = db.query(
        LLMOrder.model_name,
        func.count(LLMOrder.id).label("cnt"),
        func.coalesce(func.sum(LLMOrder.total_tokens), 0).label("tokens"),
        func.coalesce(func.sum(LLMOrder.amount_cents), 0).label("amount"),
    ).filter(LLMOrder.created_at >= since)\
     .group_by(LLMOrder.model_name).all()

    # 按天
    from sqlalchemy import cast, Date
    by_day = db.query(
        cast(LLMOrder.created_at, Date).label("day"),
        func.count(LLMOrder.id).label("cnt"),
        func.coalesce(func.sum(LLMOrder.amount_cents), 0).label("amount"),
    ).filter(LLMOrder.created_at >= since)\
     .group_by("day").order_by("day").all()

    # 活跃设备数：已绑定客户 + 最近 N 天内有 OTA 记录（避免把"上次来过但已过期"的设备算成活跃）
    active_devices = db.query(func.count(Device.id))\
        .filter(Device.last_seen_at >= since)\
        .filter(Device.customer_id.isnot(None))\
        .scalar() or 0

    return {
        "days": days,
        "order_count": int(row.order_count or 0),
        "total_tokens": int(row.total_tokens or 0),
        "total_amount_cents": int(row.total_amount or 0),
        "by_model": [
            {
                "model": m[0],
                "count": int(m[1]),
                "tokens": int(m[2]),
                "amount_cents": int(m[3]),
            } for m in by_model
        ],
        "by_day": [
            {
                "day": str(d[0]),
                "count": int(d[1]),
                "amount_cents": int(d[2]),
            } for d in by_day
        ],
        "active_devices": int(active_devices),
    }
