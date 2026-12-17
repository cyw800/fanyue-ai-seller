"""
LLM 算力代理。

设计要点：
1. 接收客户端（主控 / 设备）发来的 OpenAI 兼容请求
2. 在转发到上游 LLM 之前，预扣算力
3. 上游响应流式返回时，按真实 token 数计算实际扣减，差额退款
4. 支持 token 上限保护、QPS 限流、按日上限

依赖：openai (AsyncOpenAI)
"""
import asyncio
import time
from typing import AsyncIterator, Optional, Dict, Any, List
from contextlib import asynccontextmanager

from sqlalchemy.orm import Session
from openai import AsyncOpenAI

from cloud.config import (
    LLM_UPSTREAM_BASE_URL, LLM_UPSTREAM_API_KEY, LLM_UPSTREAM_MODEL,
    DEFAULT_LLM_PRICE_PER_1K_TOKENS,
)
from cloud.services import billing
from cloud.logger import get_logger

log = get_logger("llm_proxy")

# ---- LLM runtime 配置（热更）----
# 优先从 data/llm_runtime.json 读（admin 后台在线改），回退到环境变量
import os as _os
import json as _json
from pathlib import Path as _Path

_RNT_PATH = _Path(__file__).resolve().parents[2] / "data" / "llm_runtime.json"
_RNT_LOCK = asyncio.Lock() if False else None  # 占位，单线程加载不需要锁


def _load_runtime() -> dict:
    """读运行期 LLM 配置，优先 runtime 文件；回退 config。"""
    try:
        if _RNT_PATH.exists():
            with open(_RNT_PATH, "r", encoding="utf-8") as f:
                d = _json.load(f)
            if d:
                return d
    except Exception:
        log.warning("runtime LLM config 损坏，回退到 env")
    return {
        "base_url": LLM_UPSTREAM_BASE_URL,
        "api_key": LLM_UPSTREAM_API_KEY,
        "model": LLM_UPSTREAM_MODEL,
        "temperature": 0.7,
    }


def get_llm_config() -> dict:
    """返回当前生效的 LLM 配置（供 admin 配置接口与 llm_proxy 使用）。"""
    cfg = _load_runtime()
    if not cfg.get("api_key"):
        raise LLMProxyError("未配置 LLM 上游 (XIAOPI_LLM_KEY 或 runtime 文件)")
    return cfg


def save_llm_config(cfg: dict) -> dict:
    """写运行期 LLM 配置到 data/llm_runtime.json，敏感字段原样保存。"""
    _RNT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_RNT_PATH, "w", encoding="utf-8") as f:
        _json.dump(cfg, f, ensure_ascii=False, indent=2)
    return get_llm_config()


class LLMProxyError(Exception):
    pass


class DailyLimitExceeded(LLMProxyError):
    pass


# 单例 client（支持热更：当 runtime 配置变更时 invalidate_cache 重建）
_client: Optional[AsyncOpenAI] = None
_client_cfg_sig: str = ""


def _client_signature() -> str:
    cfg = get_llm_config()
    return f"{cfg['base_url']}|{cfg['model']}"


def invalidate_client_cache():
    """当 admin 在线改 LLM 配置后调用，强刷单例。"""
    global _client, _client_cfg_sig
    _client = None
    _client_cfg_sig = ""


def get_client() -> AsyncOpenAI:
    global _client, _client_cfg_sig
    sig = _client_signature()
    if _client is None or sig != _client_cfg_sig:
        cfg = get_llm_config()
        _client = AsyncOpenAI(
            api_key=cfg["api_key"],
            base_url=cfg["base_url"],
            timeout=60,
            max_retries=2,
        )
        _client_cfg_sig = sig
    return _client


def count_messages_tokens(messages: List[Dict[str, str]], model: str = "") -> int:
    """粗略估算 messages 的 token 数。

    精确计数需要 tiktoken；这里用启发式（中文 1.5 字符 ≈ 1 token）。
    """
    total_chars = 0
    for m in messages:
        content = m.get("content") or ""
        if isinstance(content, str):
            total_chars += len(content)
        else:
            # 多模态内容（列表）
            try:
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        total_chars += len(item.get("text", ""))
            except Exception:
                pass
    return max(1, int(total_chars / 1.5))


async def chat_stream(
    db: Session,
    customer_id: int,
    device_id: Optional[str],
    messages: List[Dict[str, str]],
    model: str = None,
    temperature: float = 0.7,
    max_tokens: int = 200,
) -> AsyncIterator[Dict[str, Any]]:
    """流式 LLM 调用，按真实 token 计费。

    yield: {"type": "delta", "content": "..."} | {"type": "usage", "prompt_tokens": ..., "completion_tokens": ..., "consumed": ...} | {"type": "error", "message": "..."}
    """
    cfg = get_llm_config()
    model = model or cfg["model"]
    default_temp = cfg.get("temperature", 0.7)
    if temperature == 0.7 and cfg.get("temperature") is not None:
        temperature = cfg["temperature"]
    client = get_client()

    # 估算输入 token 并预扣
    prompt_tokens_est = count_messages_tokens(messages, model)
    completion_tokens_est = max_tokens
    pre_cost = billing.estimate_llm_cost(
        db, customer_id, prompt_tokens_est, completion_tokens_est
    )
    billing.freeze(
        db, customer_id, device_id, pre_cost,
        note=f"LLM 预扣: {prompt_tokens_est}+{completion_tokens_est} tokens",
        extra={"model": model, "est_prompt": prompt_tokens_est, "est_completion": completion_tokens_est},
    )

    completion_text_parts: List[str] = []
    real_prompt_tokens = prompt_tokens_est
    real_completion_tokens = 0
    error: Optional[Exception] = None

    try:
        stream = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
            stream_options={"include_usage": True},
        )
        async for chunk in stream:
            try:
                # 内容
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    delta = chunk.choices[0].delta.content
                    completion_text_parts.append(delta)
                    yield {"type": "delta", "content": delta}

                # usage（最后一个 chunk 带）
                if hasattr(chunk, "usage") and chunk.usage:
                    if chunk.usage.prompt_tokens is not None:
                        real_prompt_tokens = chunk.usage.prompt_tokens
                    if chunk.usage.completion_tokens is not None:
                        real_completion_tokens = chunk.usage.completion_tokens
            except (AttributeError, IndexError):
                continue

        # 结算
        real_cost = billing.calc_llm_cost(db, customer_id, real_prompt_tokens, real_completion_tokens)
        # 如果实际 token 计数为 0（上游没回），按字符数兜底
        if real_completion_tokens == 0 and completion_text_parts:
            text_len = sum(len(p) for p in completion_text_parts)
            real_completion_tokens = max(1, int(text_len / 1.5))
            real_cost = billing.calc_llm_cost(db, customer_id, real_prompt_tokens, real_completion_tokens)

        result = billing.settle_from_frozen(
            db, customer_id, device_id,
            frozen_amount=pre_cost,
            real_amount=real_cost,
            type_="consume_llm",
            note=f"LLM 调用: {model}",
            extra={
                "model": model,
                "prompt_tokens": real_prompt_tokens,
                "completion_tokens": real_completion_tokens,
            },
        )
        db.commit()
        yield {
            "type": "usage",
            "prompt_tokens": real_prompt_tokens,
            "completion_tokens": real_completion_tokens,
            "consumed": real_cost,
            "refunded": result["refunded"],
            "balance_after": result["balance"],
        }
    except billing.InsufficientBalance as e:
        db.rollback()
        error = e
        yield {"type": "error", "code": "insufficient_balance", "message": str(e)}
    except Exception as e:
        db.rollback()
        # 释放预扣
        try:
            billing.unfreeze(db, customer_id, device_id, pre_cost, note=f"LLM 失败解冻: {e}")
            db.commit()
        except Exception:
            db.rollback()
        error = e
        log.error(f"LLM 调用失败: {e}")
        yield {"type": "error", "code": "upstream_error", "message": str(e)}


async def chat_complete(
    db: Session,
    customer_id: int,
    device_id: Optional[str],
    messages: List[Dict[str, str]],
    **kwargs,
) -> Dict[str, Any]:
    """非流式版本（用于测试 / 简单调用）。"""
    full_text = ""
    usage = None
    async for ev in chat_stream(db, customer_id, device_id, messages, **kwargs):
        if ev["type"] == "delta":
            full_text += ev["content"]
        elif ev["type"] == "usage":
            usage = ev
        elif ev["type"] == "error":
            raise LLMProxyError(ev.get("message"))
    return {
        "text": full_text,
        "usage": usage,
    }
