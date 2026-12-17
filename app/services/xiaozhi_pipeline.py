"""
xiaozhi 设备对话流水线管理器 — 按 AI-XiaoPi 的双队列双线程架构思想实现

设计要点：
1. LLM 流式生成 → token 级 push 到 TTS 文本队列
2. TTS 文本队列按标点切句 → TTS 引擎 → opus 帧 → 音频队列
3. 音频队列 → AudioRateController → 60ms/帧节奏推送
4. 每连接独立 Dialogue 历史（按 mac+session_id 区分），实现多轮上下文
5. 打断机制：abort 标志 + 队列清理
6. 工具调用：注册 plugin 装饰器 + OpenAI function calling 协议
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("xiaozhi.pipeline")


# ============================================================
# 标点切分
# ============================================================

# 首句宽松切分（含逗号），后续严格（句号问号感叹号）
_FIRST_PUNCT = ("，", "、", "。", "？", "！", "；", "：", ",", "?", "!", ";", "~")
_NORM_PUNCT = ("。", "？", "！", "；", "：", "\n", ".", "?", "!", ";")


def _split_segment(text: str, is_first: bool, processed_chars: int) -> tuple[str | None, int]:
    """按标点切分句子，返回 (sentence_text, new_processed_chars)

    取**最早出现**的标点位置切分（保证流式场景下每句立即触发 TTS）。
    """
    pending = text[processed_chars:]
    if not pending:
        return None, processed_chars
    punct_set = _FIRST_PUNCT if is_first else _NORM_PUNCT
    earliest_pos = -1
    for p in punct_set:
        pos = pending.find(p)
        if pos != -1 and (earliest_pos == -1 or pos < earliest_pos):
            earliest_pos = pos
    if earliest_pos != -1:
        seg = pending[: earliest_pos + 1]
        return seg, processed_chars + len(seg)
    return None, processed_chars


# ============================================================
# 对话历史（每连接独立）
# ============================================================

import json as _json
from dataclasses import dataclass, field
from typing import Any, Generator

from sqlalchemy.orm import Session as _SaSession


@dataclass
class DialogueMessage:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str | None = None
    name: str | None = None  # tool name
    tool_call_id: str | None = None
    tool_calls: list[dict] | None = None  # assistant 的 tool_calls
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def to_dict(self) -> dict:
        d: dict[str, Any] = {"role": self.role}
        if self.role == "tool":
            d["content"] = self.content or ""
            d["tool_call_id"] = self.tool_call_id or ""
        elif self.role == "assistant" and self.tool_calls:
            d["content"] = self.content or ""
            d["tool_calls"] = self.tool_calls
        else:
            d["content"] = self.content or ""
        return d


class DialogueHistory:
    """一个连接的多轮对话历史，支持 token 上限截断"""

    def __init__(self, system_prompt: str = "", max_messages: int = 20, max_chars: int = 4000,
                 db: _SaSession | None = None, device_id: int | None = None,
                 customer_id: int | None = None, session_id: str | None = None):
        self.messages: list[DialogueMessage] = []
        if system_prompt:
            self.messages.append(DialogueMessage(role="system", content=system_prompt))
        self.max_messages = max_messages
        self.max_chars = max_chars
        # 持久化上下文（db / device_id / customer_id 都有就写库）
        self.db = db
        self.device_id = device_id
        self.customer_id = customer_id
        self.session_id = session_id
        self._db_session_row_id: int | None = None  # dialog_session.id
        if db is not None and device_id is not None and customer_id is not None:
            self._ensure_session_row()

    def _ensure_session_row(self):
        """建/复用 DialogSession 行（按 device_id 找最近一条 closed_at IS NULL 的，没就建）
        title 等首条 user message 进来时由 _persist_msg 填
        """
        from app.models import DialogSession
        from datetime import datetime
        if not self.session_id:
            import secrets
            self.session_id = secrets.token_hex(16)
        existing = self.db.query(DialogSession).filter_by(
            device_id=self.device_id, customer_id=self.customer_id, closed_at=None,
        ).order_by(DialogSession.last_active_at.desc()).first()
        if existing:
            self._db_session_row_id = existing.id
            self.session_id = existing.session_id
            existing.last_active_at = datetime.utcnow()
        else:
            row = DialogSession(
                session_id=self.session_id,
                device_id=self.device_id,
                customer_id=self.customer_id,
                title=None,
                message_count=0,
                total_tokens=0,
            )
            self.db.add(row)
            self.db.flush()
            self._db_session_row_id = row.id

    def _persist_msg(self, msg: DialogueMessage):
        """把单条 DialogueMessage 写到 dialog_message 表（upsert 风格：无则增）"""
        if self.db is None or self._db_session_row_id is None:
            return
        from app.models import DialogMessage as DbDialogMessage
        from datetime import datetime
        row = DbDialogMessage(
            session_id=self._db_session_row_id,
            role=msg.role,
            content=msg.content,
            name=msg.name,
            tool_call_id=msg.tool_call_id,
            tool_calls_json=_json.dumps(msg.tool_calls, ensure_ascii=False) if msg.tool_calls else None,
            prompt_tokens=msg.prompt_tokens,
            completion_tokens=msg.completion_tokens,
        )
        self.db.add(row)
        # 同步 session 统计
        from app.models import DialogSession
        sess = self.db.query(DialogSession).filter_by(id=self._db_session_row_id).first()
        if sess:
            sess.message_count = (sess.message_count or 0) + 1
            sess.last_active_at = datetime.utcnow()
            sess.total_tokens = (sess.total_tokens or 0) + (msg.prompt_tokens or 0) + (msg.completion_tokens or 0)
            if not sess.title and msg.role == "user" and msg.content:
                sess.title = msg.content[:20]
        # 真正 commit 由调用方负责（pipeline.run 末尾 commit 一次）

    def set_system(self, prompt: str):
        if self.messages and self.messages[0].role == "system":
            self.messages[0].content = prompt
        else:
            self.messages.insert(0, DialogueMessage(role="system", content=prompt))

    def append(self, msg: DialogueMessage):
        self.messages.append(msg)
        # 持久化：跳过 system（_ensure_session_row 已写过）
        if msg.role != "system":
            self._persist_msg(msg)
        self._truncate()

    def _truncate(self):
        # 保留 system + 最近 max_messages 条
        if len(self.messages) > self.max_messages + 1:
            self.messages = [self.messages[0]] + self.messages[-self.max_messages:]
        # 总字符数限制
        total = sum(len(m.content or "") for m in self.messages)
        while total > self.max_chars and len(self.messages) > 2:
            # 删第二条（保留 system + 最近对话）
            self.messages.pop(1)
            total = sum(len(m.content or "") for m in self.messages)

    def to_openai_messages(self) -> list[dict]:
        return [m.to_dict() for m in self.messages]

    def clear(self):
        sys_msg = self.messages[0] if self.messages and self.messages[0].role == "system" else None
        self.messages = [sys_msg] if sys_msg else []
        # 不清 db，标记当前 session 关闭
        if self.db is not None and self._db_session_row_id is not None:
            from app.models import DialogSession
            from datetime import datetime
            sess = self.db.query(DialogSession).filter_by(id=self._db_session_row_id).first()
            if sess:
                sess.closed_at = datetime.utcnow()


# ============================================================
# 工具注册中心
# ============================================================

@dataclass
class ToolDef:
    name: str
    description: str
    parameters: dict  # OpenAI JSON schema
    handler: Callable[..., Any]  # async func(conn=None, **kwargs) -> str | dict


_TOOL_REGISTRY: dict[str, ToolDef] = {}


def register_tool(name: str, description: str, parameters: dict):
    """装饰器：注册一个 function call 工具"""
    def decorator(func: Callable):
        _TOOL_REGISTRY[name] = ToolDef(
            name=name,
            description=description,
            parameters=parameters,
            handler=func,
        )
        return func
    return decorator


def list_tools() -> list[dict]:
    """导出 OpenAI 格式的 tools 列表"""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        }
        for t in _TOOL_REGISTRY.values()
    ]


def call_tool(name: str, arguments: dict, conn_ctx: dict | None = None) -> str:
    """同步执行工具，返回字符串结果"""
    t = _TOOL_REGISTRY.get(name)
    if t is None:
        return f"工具 {name} 未注册"
    try:
        kwargs = dict(arguments or {})
        if conn_ctx is not None:
            kwargs["conn"] = conn_ctx
        result = t.handler(**kwargs)
        if asyncio.iscoroutine(result):
            # 在同步调用中遇到 async 函数 — 简化处理：直接返回异步结果标记
            return f"[{name}] 是异步工具，请用 await 调用"
        if isinstance(result, dict):
            return json.dumps(result, ensure_ascii=False)
        return str(result) if result is not None else "完成"
    except Exception as e:
        return f"工具 {name} 调用失败：{e}"


# ============================================================
# 内置工具（凡越专属）
# ============================================================

@register_tool(
    name="get_current_time",
    description="当用户问现在几点/今天日期/星期几等时间问题时调用。返回当前日期/时间/星期。",
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)
def get_current_time() -> str:
    from datetime import datetime
    now = datetime.now()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    return f"现在时间是 {now.strftime('%Y年%m月%d日')} {now.strftime('%H:%M')}，{weekdays[now.weekday()]}"


@register_tool(
    name="search_courses",
    description="当用户询问凡越知识库的课程（如有哪些课程/抖音运营课/AI 课）时调用。可按关键词模糊搜索课程名。",
    parameters={
        "type": "object",
        "properties": {
            "keyword": {
                "type": "string",
                "description": "课程关键词，比如抖音/AI/小红书等。不传则返回全部课程概览。",
            },
        },
        "required": [],
    },
)
def search_courses(keyword: str = "") -> str:
    """查询凡越知识库课程列表（同步读 SQLite）"""
    from app.db import SessionLocal
    from app.models import Course
    db = SessionLocal()
    try:
        q = db.query(Course)
        if keyword:
            kw = f"%{keyword}%"
            q = q.filter(Course.title.like(kw))
        courses = q.order_by(Course.id.asc()).limit(20).all()
        if not courses:
            return f"暂无相关课程"
        lines = [f"共找到 {len(courses)} 门课程："]
        for c in courses:
            price = f"{c.price_cents/100:.0f}元" if c.price_cents else "免费"
            lines.append(f"{c.id}. {c.title}（{price}）")
        return "\n".join(lines)
    finally:
        db.close()


@register_tool(
    name="get_customer_balance",
    description="当用户问我的余额/还能用多久/还有多少钱时调用，查询当前设备绑定客户的账户余额。",
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)
def get_customer_balance(conn: dict | None = None) -> str:
    if not conn or "customer_id" not in conn:
        return "无法识别客户身份"
    from app.db import SessionLocal
    from app.services import wallet
    from app.models import Customer
    db = SessionLocal()
    try:
        cust = db.query(Customer).filter(Customer.id == conn["customer_id"]).first()
        if not cust:
            return "客户信息不存在"
        balance = wallet.get_balance(db, cust.id)
        return f"您当前的余额是 {balance/100:.2f} 元"
    finally:
        db.close()


@register_tool(
    name="change_role",
    description=(
        "当用户想切换 AI 角色/性格/语气时调用。可选角色：默认助手、邻家伙伴、"
        "阳光青年、知性小姐姐、亲切大姐姐、英语老师、湾湾小何、香港仔、广州阿姐、"
        "English Coach、Friendly Buddy。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "role_name": {
                "type": "string",
                "description": "要切换到的角色名（必须用上面的角色原名，如：湾湾小何、阳光青年）",
            },
        },
        "required": ["role_name"],
    },
)
def change_role(role_name: str, conn: dict | None = None) -> str:
    """切换 system prompt（角色）+ 同步角色音色（按当前服务商映射）"""
    from app.services.role_prompts import (
        ROLE_PROMPTS, build_system_prompt, device_speech_persona,
    )
    from app.services.tts_voices import current_provider_kind, map_role_voice
    p = ROLE_PROMPTS.get(role_name)
    if not p:
        return f"不支持的角色，可选：{', '.join(ROLE_PROMPTS.keys())}"
    if conn is not None:
        # 2026-09-07：与 WS 注册链路对齐——人设（SpeechConfig.persona_prompt）> custom 人设 > 角色预设，
        # 切角色后仍叠加直播话术配置人设（实时链路人设统一来源），重连前后保持一致
        persona_prompt = None
        custom_prompt = None
        sales_mode = None
        try:
            from app.db import SessionLocal
            from app.models import Device as _Dev
            with SessionLocal() as _db:
                _dev = _db.get(_Dev, conn.get("device_id")) if conn.get("device_id") else None
                if _dev is not None:
                    persona_prompt = device_speech_persona(_db, _dev)
                    if getattr(_dev, "role_prompt_mode", "preset") == "custom":
                        custom_prompt = getattr(_dev, "custom_prompt", None)
                    sales_mode = getattr(_dev, "sales_mode", None)
        except Exception:
            persona_prompt, custom_prompt = None, None
        conn["system_prompt"] = build_system_prompt(
            role_name,
            custom_prompt=custom_prompt,
            persona_prompt=persona_prompt,
            sales_mode=sales_mode,
        )
        # 角色切换 → 音色联动（按当前启用的 TTS 服务商映射，立即生效）
        try:
            from app.db import SessionLocal
            with SessionLocal() as _db:
                kind = current_provider_kind(_db)
            conn["role_voice"] = map_role_voice(role_name, kind)
        except Exception:
            conn["role_voice"] = p.get("voice")
    # 让 Database 里的 device.ai_role 也跟着改，下次连接保持一致
    if conn is not None and "device_id" in conn:
        try:
            from app.db import SessionLocal
            from app.models import Device
            with SessionLocal() as db:
                d = db.query(Device).filter_by(id=conn["device_id"]).first()
                if d:
                    d.ai_role = role_name
                    db.commit()
        except Exception:
            pass
    return f"已切换到{role_name}模式"


# ============================================================
# 流水线执行器
# ============================================================

@dataclass
class PipelineResult:
    """单次对话结果"""
    stt_text: str
    reply_text: str
    tool_calls: list[dict] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    aborted: bool = False
    error: str | None = None


class AbortSignal:
    """可被外部打断的信号"""
    def __init__(self):
        self._flag = False
    def set(self):
        self._flag = True
    def clear(self):
        self._flag = False
    @property
    def triggered(self) -> bool:
        return self._flag


class PipelineRunner:
    """单次对话流水线：STT 文本 → 流式 LLM → 流式 TTS → opus 帧

    用法：
        runner = PipelineRunner(
            conn=ws, dialogue=history, rate_controller=rc,
            db=db, customer_id=cid, device_id=did,
            system_prompt="...", tts_voice="...",
        )
        result = await runner.run(stt_text)
    """

    # 句末标点
    _PUNCT_RE = re.compile(r"([。！？!?；;\n])")

    def __init__(
        self,
        *,
        conn: Any,  # websocket
        dialogue: DialogueHistory,
        rate_controller: Any,  # AudioRateController
        db: Any,
        customer_id: int | None,
        device_id: int | None,
        system_prompt: str,
        abort_signal: AbortSignal,
        tts_voice: str | None = None,  # None = 按启用的 provider 用默认音色
        max_tool_depth: int = 3,
    ):
        self.conn = conn
        self.dialogue = dialogue
        self.rate_controller = rate_controller
        self.db = db
        self.customer_id = customer_id
        self.device_id = device_id
        self.system_prompt = system_prompt
        self.abort_signal = abort_signal
        self.tts_voice = tts_voice
        self.max_tool_depth = max_tool_depth

    async def _send_json(self, payload: dict):
        try:
            if self.conn.client_state.name == "CONNECTED":
                await self.conn.send_json(payload)
        except Exception as e:
            log.debug("send_json failed: %s", e)

    async def _send_bytes(self, data: bytes):
        try:
            if self.conn.client_state.name == "CONNECTED":
                await self.conn.send_bytes(data)
        except Exception as e:
            log.debug("send_bytes failed: %s", e)

    async def run(self, stt_text: str) -> PipelineResult:
        """执行一次完整对话（含可能的 function call 递归）"""
        from app.services import llm as llm_svc
        from app.services import tts as tts_svc

        self.abort_signal.clear()

        # 1) 写用户消息到历史
        self.dialogue.append(DialogueMessage(role="user", content=stt_text))
        # 2) 同步 system_prompt
        self.dialogue.set_system(self.system_prompt)

        depth = 0
        full_reply = ""
        all_tool_calls: list[dict] = []
        total_prompt = 0
        total_completion = 0
        aborted = False
        error = None

        while depth <= self.max_tool_depth:
            depth += 1
            if self.abort_signal.triggered:
                aborted = True
                break

            messages = self.dialogue.to_openai_messages()
            tools = list_tools() if depth == 1 else None  # 只在第一轮允许工具调用

            # LLM 流式
            try:
                text_buffer = ""
                opus_buffer: list[bytes] = []
                first_sentence_done = False
                is_first_segment = True
                processed_chars = 0
                sent_first_frame = False

                # 通知设备：TTS 开始
                await self._send_json({"type": "tts", "state": "start"})

                for chunk in llm_svc.stream_chat(
                    self.db, messages,
                    customer_id=self.customer_id,
                    device_id=self.device_id,
                    tools=tools,
                    # av110：实时对话必须关思考。qwen3.7-flash 默认先吐 1500+ 字思考链，
                    #   既拖慢首字又占满 max_tokens；实测关掉后首字 0.55s / 总 1.19s。
                    disable_thinking=True,
                    # 口语回复要短
                    max_tokens=512,
                ):
                    if self.abort_signal.triggered:
                        aborted = True
                        break

                    # av110：LLM 内部错误串（[LLM 超时]/[LLM 异常：xx]/[LLM 首字超时：..]）
                    #   是给运维看的，绝不能进 TTS 被念出来。发现即中止本轮。
                    if chunk.error_code or (
                        chunk.text and chunk.text.lstrip().startswith("[LLM ")
                    ):
                        log.error(
                            "llm stream internal error, abort this turn: code=%s text=%r",
                            chunk.error_code, (chunk.text or "")[:120],
                        )
                        error = chunk.error_code or "llm_internal_error"
                        break

                    if chunk.text:
                        text_buffer += chunk.text
                        full_reply += chunk.text

                        # 标点切句
                        seg, processed_chars = _split_segment(
                            text_buffer, is_first_segment, processed_chars
                        )
                        if seg is None:
                            continue

                        # av111：切出的片段若只有空白（典型是 LLM 输出的换行），
                        #   _NORM_PUNCT 里的换行符会把它当成合法句子切出来（长度 1）。
                        #   送进 TTS 会触发 synthesize_text 的 strip() 空判 -> 抛
                        #   RuntimeError("empty text") -> 日志刷 Traceback 且设备静默，
                        #   实测一次直播刷了 16 条。这里直接跳过，不通知设备也不合成。
                        if not seg.strip():
                            continue

                        is_first_segment = False

                        # 通知设备：本句开始
                        await self._send_json({
                            "type": "tts", "state": "sentence_start",
                            "text": seg[:200],
                        })

                        # TTS 合成 → opus 帧
                        try:
                            frames = await tts_svc.synthesize_opus_frames(
                                seg, db=self.db, target_sample_rate=16000,
                                voice=self.tts_voice,
                                device_id=self.device_id,
                            )
                            if frames:
                                if not sent_first_frame:
                                    # 第一次发送前 reset 流控器
                                    self.rate_controller.reset()
                                    sent_first_frame = True
                                # 入队（按 60ms/帧节奏推送）
                                await self.rate_controller.send(frames)
                                opus_buffer.extend(frames)
                        except Exception as e:
                            log.exception("TTS error in pipeline: %s", e)

                    if chunk.tool_calls:
                        # 工具调用完成
                        all_tool_calls.extend(chunk.tool_calls)

                    if chunk.usage:
                        total_prompt += int(chunk.usage.get("prompt_tokens", 0))
                        total_completion += int(chunk.usage.get("completion_tokens", 0))

                    if chunk.finish_reason == "tool_calls" and chunk.tool_calls:
                        # 工具调用模式
                        pass
                    elif chunk.finish_reason == "stop" and not text_buffer:
                        # 真正完成（无文本，纯工具）
                        break

                # 收尾：处理剩余文本
                if text_buffer[processed_chars:]:
                    remaining = text_buffer[processed_chars:]
                    # av110：双保险，任何残留的错误串都不送 TTS
                    if remaining.lstrip().startswith("[LLM "):
                        log.error("drop leftover internal error text before TTS: %r", remaining[:120])
                        remaining = ""
                    if remaining.strip():
                        await self._send_json({
                            "type": "tts", "state": "sentence_start",
                            "text": remaining[:200],
                        })
                        try:
                            frames = await tts_svc.synthesize_opus_frames(
                                remaining, db=self.db, target_sample_rate=16000,
                                voice=self.tts_voice,
                                device_id=self.device_id,
                            )
                            if frames:
                                if not sent_first_frame:
                                    self.rate_controller.reset()
                                    sent_first_frame = True
                                await self.rate_controller.send(frames)
                                opus_buffer.extend(frames)
                        except Exception as e:
                            log.exception("TTS tail error: %s", e)

                # 等流控器清空再发 stop
                if sent_first_frame:
                    try:
                        await self.rate_controller.wait_drain(timeout=20)
                    except Exception:
                        pass
                await self._send_json({"type": "tts", "state": "stop"})

                # 写 assistant 消息到历史
                if full_reply.strip():
                    self.dialogue.append(DialogueMessage(role="assistant", content=full_reply.strip()))

            except Exception as e:
                log.exception("LLM stream error: %s", e)
                error = str(e)
                await self._send_json({"type": "tts", "state": "stop"})
                break

            # 处理工具调用
            if all_tool_calls and depth <= self.max_tool_depth:
                # 把 tool_calls 写入历史
                self.dialogue.append(DialogueMessage(
                    role="assistant",
                    content=full_reply or "",
                    tool_calls=[
                        {
                            "id": tc.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": tc.get("name", ""),
                                "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False),
                            },
                        }
                        for tc in all_tool_calls
                    ],
                ))
                # 执行每个工具，写 tool 消息
                for tc in all_tool_calls:
                    if self.abort_signal.triggered:
                        break
                    name = tc.get("name", "")
                    args = tc.get("arguments", {})
                    conn_ctx = {
                        "customer_id": self.customer_id,
                        "device_id": self.device_id,
                        "system_prompt": self.system_prompt,
                    }
                    result = call_tool(name, args, conn_ctx)
                    self.dialogue.append(DialogueMessage(
                        role="tool",
                        content=result,
                        name=name,
                        tool_call_id=tc.get("id", ""),
                    ))
                    # 如果是 change_role，更新 system_prompt
                    if name == "change_role" and conn_ctx.get("system_prompt") != self.system_prompt:
                        self.system_prompt = conn_ctx["system_prompt"]
                        self.dialogue.set_system(self.system_prompt)
                # 重置 LLM 流，进入下一轮
                all_tool_calls.clear()
                full_reply = ""
                continue
            break  # 没有工具调用，结束

        # 给设备发 LLM 文本（用于显示）
        if full_reply.strip():
            await self._send_json({
                "type": "llm",
                "emotion": "neutral",
                "text": full_reply.strip(),
            })

        # 持久化：把整轮对话 commit 到 DB
        if self.db is not None:
            try:
                self.db.commit()
            except Exception:
                self.db.rollback()

        return PipelineResult(
            stt_text=stt_text,
            reply_text=full_reply,
            tool_calls=all_tool_calls,
            prompt_tokens=total_prompt,
            completion_tokens=total_completion,
            aborted=aborted,
            error=error,
        )
