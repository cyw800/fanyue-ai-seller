"""LLM 调用服务

设计：
- 按 priority 升序从 llm_provider 表选第一个 enabled 的 provider
- 调用 OpenAI 兼容协议 chat.completions（DeepSeek / 通义千问 / 智谱 GLM 都兼容）
- 真实返回 token 数 + 文本，按 ModelPricing 扣费
- 没有 enabled provider 时回退到 mock（不扣费，记 log）
- 流式输出：stream_chat() 是 generator，按 token yield 文本片段
- 工具调用：tool_chat() 支持 OpenAI function calling 协议
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Generator

import requests
from loguru import logger
from sqlalchemy.orm import Session

from app.models import LLMOrder, LLMProvider, ModelPricing, WalletLog
from app.services import pricing, wallet


@dataclass
class LLMResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    amount_cents: int
    order_id: str
    new_balance_cents: int
    provider_name: str
    model_name: str
    used_mock: bool = False


@dataclass
class StreamChunk:
    """流式 LLM 单个 chunk"""
    text: str = ""
    finish_reason: str | None = None
    tool_calls: list[dict] = field(default_factory=list)  # OpenAI 格式的 tool_call delta
    usage: dict | None = None  # 最后一个 chunk 的 usage
    error_code: str | None = None  # xiaopi 风格：upstream_timeout / upstream_error / insufficient_balance


@dataclass
class ToolCallResult:
    """单次工具调用的完整结果（流式累积）"""
    id: str
    name: str
    arguments: dict


# ============================================================
# Provider 选路
# ============================================================

def pick_llm_provider(db: Session, device_id: int | None = None) -> LLMProvider | None:
    """按 priority 升序选第一个 enabled 的 LLMProvider。返回 None 表示无可用 provider。

    2026-08-30 起支持设备级自选：
      - 如果 device_id 关联的 Device.llm_provider_id 指向一个 enabled 的 provider，优先用它
      - 再用 device.llm_model（如有）覆盖 provider.model_name（仅本次调用，不写库）
    """
    if device_id:
        try:
            from app.models import Device
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev and dev.llm_provider_id:
                p = db.query(LLMProvider).filter_by(
                    id=dev.llm_provider_id, enabled=True  # noqa: E712
                ).first()
                if p:
                    return p
        except Exception:
            pass
    return db.query(LLMProvider).filter(
        LLMProvider.enabled == True  # noqa: E712
    ).order_by(LLMProvider.priority.asc(), LLMProvider.id.asc()).first()


def pick_llm_model_name(db: Session, provider: LLMProvider, device_id: int | None = None) -> str:
    """取本次调用要用的 model_name：设备自选 > provider 默认"""
    if device_id and provider:
        try:
            from app.models import Device
            dev = db.query(Device).filter_by(id=device_id).first()
            if dev and dev.llm_model and dev.llm_provider_id == provider.id:
                return dev.llm_model.strip()
        except Exception:
            pass
    return provider.model_name if provider else "local-mock"


def _parse_extra(s: str | None) -> dict[str, Any]:
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        return {}


# ============================================================
# 真实 OpenAI 兼容协议调用
# ============================================================

def _do_call_openai_compat(provider: LLMProvider, messages: list[dict], extra: dict,
                           timeout_override: float | None = None) -> dict:
    """POST {base_url}/chat/completions

    messages: [{"role":"system","content":"..."}, {"role":"user","content":"..."}]
    返回解析后的 JSON dict；失败抛 RuntimeError。

    timeout_override: 本次调用显式覆盖超时秒数（优先生效）。av74：一键生成话术需
    输出超大 JSON（persona 4 段 + direct_plan 近 30 条），而 bailian 的 qwen3.7-flash 是
    推理模型(带 reasoning_content)，完整生成实测需 30-40s，超过 extra_config 默认 30s
    会被 Read timed out 掐断 → 误报「AI 服务连不上」。给调用方传入更长 timeout 解决。
    """
    url = provider.base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {provider.api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": provider.model_name,
        "messages": messages,
        "stream": False,
    }
    # 透传 provider 额外配置（temperature/max_tokens/top_p...）
    for k in ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty",
              "enable_thinking"):  # av81：推理模型(如 qwen3.7-flash)默认开思考，思考链吞掉绝大多数 max_tokens
        if k in extra:
            payload[k] = extra[k]

    timeout = timeout_override if timeout_override is not None else float(extra.get("timeout", 30))
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"LLM {provider.name} HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


# ============================================================
# Mock 兜底（没有 provider 时用）
# ============================================================

def _mock_call(model_name: str, prompt: str) -> tuple[str, int, int]:
    text = f"[mock 回复] 你说的是：{prompt[:60]}"
    prompt_tokens = max(len(prompt) // 2, 1)
    completion_tokens = 80
    time.sleep(0.05)
    return text, prompt_tokens, completion_tokens


# ============================================================
# 主入口：扣费 + 调用 + 写订单
# ============================================================

def call_llm(
    db: Session,
    customer_id: int,
    device_id: int,
    prompt: str,
    *,
    system_prompt: str | None = None,
    conversation: list[dict] | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    disable_thinking: bool | None = None,
) -> LLMResult:
    """调用 LLM + 自动扣费 + 写订单 + 写流水。

    - conversation: 多轮上下文 [{"role":..,"content":..}, ...]，会和 system_prompt + 当前 prompt 拼成 messages
    - 没传 conversation 时按 [system, user(prompt)] 拼
    - max_tokens: 覆盖 provider.extra_config 里的默认值（某些 provider 默认 1024，
      生成超长 JSON 会被截断）。传入则本次调用强制用该值。
    - timeout: 本次调用显式覆盖上游请求超时秒数（av74：一键生成话术需输出超大 JSON，
      bailian qwen3.7-flash 推理模型实测完整生成需 30-40s，超过默认 30s 会被掐断误报断网）。
      不传则沿用 extra_config.timeout / 默认 30。
    - disable_thinking: av81。推理模型（如 qwen3.7-flash）默认开思考，reasoning_content 思考链
      会吞掉绝大多数 max_tokens，导致需要输出超大严格 JSON 的场景正文被截断、解析失败。
      设为 True 时本次调用带 enable_thinking=false，正文 100% 可用于输出，实测提速 5-8 倍且 JSON 完整。
      仅影响本次调用，不写回 provider 配置。实时对话等需要思考能力的场景勿传。
    """
    provider = pick_llm_provider(db, device_id=device_id)
    used_mock = provider is None
    provider_name = provider.name if provider else "mock"
    # 2026-08-30：设备级自选 model 覆盖 provider 默认（仅本次调用，不写库）
    model_name = pick_llm_model_name(db, provider, device_id=device_id)

    # ---- 1) 调用 LLM ----
    if provider is None:
        text, prompt_tokens, completion_tokens = _mock_call(model_name, prompt)
    else:
        extra = _parse_extra(provider.extra_config)
        # 本次调用强制覆盖 max_tokens（不写回 provider 配置，仅当次生效）
        # 生成超长 JSON（话术配置 direct_plan）场景必须放大，否则被默认 1024 截断
        if max_tokens:
            extra["max_tokens"] = max_tokens
        # av81：推理模型长 JSON 场景关闭思考（reasoning 挤占正文致截断）
        if disable_thinking:
            extra["enable_thinking"] = False
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if conversation:
            messages.extend(conversation)
        if prompt:
            messages.append({"role": "user", "content": prompt})
        try:
            data = _do_call_openai_compat(provider, messages, extra, timeout_override=timeout)
            choice = data["choices"][0]
            text = choice["message"]["content"]
            usage = data.get("usage", {})
            prompt_tokens = int(usage.get("prompt_tokens", max(len(prompt) // 2, 1)))
            completion_tokens = int(usage.get("completion_tokens", 80))
        except Exception as e:
            # 真实调用失败时回退到 mock，不让设备哑掉
            text = f"[LLM 异常：{provider.name}] {e}"
            prompt_tokens = max(len(prompt) // 2, 1)
            completion_tokens = 80

    total_tokens = prompt_tokens + completion_tokens

    # ---- 2) 算价（2026-09-04 财务中心下线：只记订单金额，不再预检余额、不再扣费）----
    # 计费后续统一由「算力码」体系承担（仅 AI 直播场景）。
    if used_mock:
        amount = 0
    else:
        amount = pricing.calculate_cost_cents(model_name, prompt_tokens, completion_tokens, db)
        if amount == 0:
            # ModelPricing 没配，自动按 1 分兜底（最便宜）
            amount = 1
    new_balance = wallet.get_balance(db, customer_id)

    # ---- 4) 写订单 ----
    order_id = uuid.uuid4().hex[:24]
    order = LLMOrder(
        order_id=order_id,
        device_id=device_id,
        customer_id=customer_id,
        model_name=model_name,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        amount_cents=amount,
        status="success",
    )
    db.add(order)
    db.flush()

    # 回写 order_id 到钱包流水
    if amount > 0:
        wl = db.query(WalletLog).filter(
            WalletLog.customer_id == customer_id,
            WalletLog.ref_order_id.is_(None),
        ).order_by(WalletLog.id.desc()).first()
        if wl:
            wl.ref_order_id = order_id

    db.commit()

    return LLMResult(
        text=text,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        amount_cents=amount,
        order_id=order_id,
        new_balance_cents=new_balance,
        provider_name=provider_name,
        model_name=model_name,
        used_mock=used_mock,
    )


# ============================================================
# 流式调用（边生成边 yield，供 TTS 流式推送使用）
# ============================================================

def stream_chat(
    db: Session,
    messages: list[dict],
    *,
    customer_id: int | None = None,
    device_id: int | None = None,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    disable_thinking: bool | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
) -> Generator[StreamChunk, None, None]:
    """流式调用 LLM，边生成边 yield StreamChunk

    - messages: OpenAI 格式的对话
    - tools: OpenAI 格式的函数列表（function calling）
    - customer_id/device_id: 若提供，会写订单 + 扣费（基于最终 token 用量）
    - 不传则不计费（用于内部工具调用等场景）

    yield StreamChunk.text: 文本 token（可累积成完整回复）
    yield StreamChunk.tool_calls: 函数调用 delta（OpenAI 原始格式）
    yield StreamChunk.usage: 仅在最后一个 chunk 包含

    - disable_thinking: av110。推理模型（qwen3.7-flash 等）默认开思考，会先吐一大段
      reasoning_content 再吐正文。TTS 实时对话必须设 True，否则思考链白白占满首字窗口。
    - max_tokens / timeout: av110。允许调用方覆盖 provider.extra_config 的默认值。
    """
    provider = pick_llm_provider(db, device_id=device_id)
    if provider is None:
        # 无 provider 时 mock 一个流式效果
        prompt_text = messages[-1].get("content", "") if messages else ""
        mock_text = f"[mock 流式回复] 你说的是：{prompt_text[:60]}"
        for ch in mock_text:
            yield StreamChunk(text=ch)
            time.sleep(0.005)
        # 估 token
        prompt_tokens = max(len(prompt_text) // 2, 1)
        completion_tokens = len(mock_text) // 2
        yield StreamChunk(
            finish_reason="stop",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        )
        return

    extra = _parse_extra(provider.extra_config)
    # 设备级自选 model 覆盖 provider 默认
    effective_model = pick_llm_model_name(db, provider, device_id=device_id)
    url = provider.base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {provider.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": effective_model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},  # 让最后一个 chunk 带 usage
    }
    # 透传可选参数
    for k in ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty"):
        if k in extra:
            payload[k] = extra[k]
    # 工具调用
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice

    timeout = float(timeout if timeout is not None else extra.get("timeout", 60))
    # av110：调用方可覆盖 max_tokens（实时对话要短，话术生成要长）
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if disable_thinking:
        payload["enable_thinking"] = False
    # av110：首字窗口可配。推理模型思考期很长，10s 是纯正文模型的假设。
    FIRST_TOKEN_TIMEOUT_S = float(extra.get("first_token_timeout", 10.0))
    if disable_thinking:
        FIRST_TOKEN_TIMEOUT_S = float(extra.get("first_token_timeout_nothink", 8.0))
    accumulated_text = ""
    tool_calls_acc: dict[int, dict] = {}  # index -> {id, name, arguments_str}
    final_usage: dict | None = None
    finish_reason = None
    first_token_seen = False
    request_start = time.time()

    try:
        with requests.post(url, headers=headers, json=payload, timeout=timeout, stream=True) as resp:
            if resp.status_code != 200:
                err_text = resp.text[:300]
                logger.warning("llm.stream http={} provider={} ms={} body={}",
                               resp.status_code, provider.name,
                               int((time.time() - request_start) * 1000), err_text[:200])
                yield StreamChunk(text=f"[LLM 异常：{provider.name}] HTTP {resp.status_code}: {err_text}",
                                  finish_reason="error",
                                  error_code="upstream_http_%d" % resp.status_code)
                return
            logger.info("llm.stream http=200 provider={} model={} timeout={:.1f}s, awaiting first token",
                        provider.name, provider.model_name, timeout)
            for line in resp.iter_lines():
                # av110：原实现只在空行里检查首字超时，且只认 delta.content。
                #   推理模型先吐 reasoning_content → 被判成"没有首字" → 10s 报超时 →
                #   错误字符串被当正文送 TTS 播出来。现改为每行都检查（含空行）。
                if not line:
                    # 空行是 SSE 分隔；检查是否首字超时
                    if not first_token_seen and (time.time() - request_start) > FIRST_TOKEN_TIMEOUT_S:
                        waited_ms = int((time.time() - request_start) * 1000)
                        logger.error("llm.stream first_token_timeout provider={} waited_ms={}",
                                     provider.name, waited_ms)
                        yield StreamChunk(text=f"[LLM 首字超时：等待超过 {FIRST_TOKEN_TIMEOUT_S:.0f} 秒]")
                        yield StreamChunk(finish_reason="error")
                        return
                    continue
                if isinstance(line, bytes):
                    line = line.decode("utf-8", errors="ignore")
                if not line.startswith("data:"):
                    continue
                payload_str = line[5:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    obj = json.loads(payload_str)
                except Exception:
                    continue
                choices = obj.get("choices") or []
                # 处理 usage chunk（stream_options 开启时，最后一个 chunk 只有 usage）
                if obj.get("usage"):
                    final_usage = obj["usage"]
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                content = delta.get("content") or ""
                # av110：推理链 / 工具增量也算"上游有响应"，否则思考阶段被误判成首字超时
                reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                finish_reason = choices[0].get("finish_reason") or finish_reason
                if (content or reasoning or delta.get("tool_calls")) and not first_token_seen:
                    first_token_seen = True
                    logger.info("llm.stream first_token provider={} waited_ms={} kind={}",
                                provider.name, int((time.time() - request_start) * 1000),
                                "reasoning" if (reasoning and not content) else "content")
                # 累积正文
                if content:
                    accumulated_text += content
                    yield StreamChunk(text=content)
                # 累积 tool_calls
                if delta.get("tool_calls"):
                    for tc_delta in delta["tool_calls"]:
                        idx = tc_delta.get("index", 0)
                        if idx not in tool_calls_acc:
                            tool_calls_acc[idx] = {
                                "id": tc_delta.get("id", ""),
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            }
                        slot = tool_calls_acc[idx]
                        if tc_delta.get("id"):
                            slot["id"] = tc_delta["id"]
                        if tc_delta.get("function"):
                            fn = tc_delta["function"]
                            if fn.get("name"):
                                slot["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += fn["arguments"]
                # 中间 chunk 也 yield 一次（让调用方看到 finish_reason）
                if finish_reason:
                    yield StreamChunk(finish_reason=finish_reason)
        # 收尾：把累积的 tool_calls 也 yield 一次
        tool_calls_out = []
        for idx in sorted(tool_calls_acc.keys()):
            tc = tool_calls_acc[idx]
            try:
                args = json.loads(tc["function"]["arguments"]) if tc["function"]["arguments"] else {}
            except Exception:
                args = {"_raw": tc["function"]["arguments"]}
            tool_calls_out.append({
                "id": tc["id"] or f"call_{idx}",
                "name": tc["function"]["name"],
                "arguments": args,
            })
        yield StreamChunk(
            text="",
            finish_reason=finish_reason,
            tool_calls=tool_calls_out,
            usage=final_usage,
        )
        # 写订单 + 扣费（基于累积 token）
        if customer_id is not None and device_id is not None and final_usage:
            _record_order(
                db, customer_id, device_id,
                provider.name, effective_model,
                final_usage, accumulated_text,
            )
    except requests.Timeout:
        logger.error("llm.stream timeout provider={} waited_ms={}",
                     provider.name, int((time.time() - request_start) * 1000))
        yield StreamChunk(text="[LLM 超时] 请稍后重试")
        yield StreamChunk(finish_reason="timeout", error_code="upstream_timeout")
    except Exception as e:
        logger.exception("llm.stream error provider={} waited_ms={} err={}",
                         provider.name, int((time.time() - request_start) * 1000), e)
        yield StreamChunk(text=f"[LLM 异常：{provider.name}] {e}")
        yield StreamChunk(finish_reason="error", error_code="upstream_error")


def _record_order(db: Session, customer_id: int, device_id: int,
                  provider_name: str, model_name: str,
                  usage: dict, full_text: str):
    """流式调用结束后写订单 + 扣费"""
    prompt_tokens = int(usage.get("prompt_tokens", 0))
    completion_tokens = int(usage.get("completion_tokens", 0))
    # xiaopi 写法：上游不返 usage 时按字符数/1.5 估算兜底（中文 1.5 字 ≈ 1 token）
    if prompt_tokens == 0 and completion_tokens == 0:
        # 找不到原始 messages 时无法估算 input；output 按 full_text 长度估
        if full_text:
            completion_tokens = max(1, int(len(full_text) / 1.5))
            prompt_tokens = 1  # 至少 1，避免 0 分被 pricing 跳过
        else:
            return
    total_tokens = prompt_tokens + completion_tokens
    amount = pricing.calculate_cost_cents(model_name, prompt_tokens, completion_tokens, db)
    if amount == 0:
        amount = 1
    # 2026-09-04 财务中心下线：不再扣钱包余额，只记订单（计费归算力码体系）
    order_id = uuid.uuid4().hex[:24]
    order = LLMOrder(
        order_id=order_id,
        device_id=device_id,
        customer_id=customer_id,
        model_name=model_name,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        amount_cents=amount,
        status="success",
    )
    db.add(order)
    db.flush()
    wl = db.query(WalletLog).filter(
        WalletLog.customer_id == customer_id,
        WalletLog.ref_order_id.is_(None),
    ).order_by(WalletLog.id.desc()).first()
    if wl:
        wl.ref_order_id = order_id
    db.commit()
