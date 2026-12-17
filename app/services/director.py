# -*- coding: utf-8 -*-
"""导播执行器（director）—— 2026-09-03：让 SpeechConfig.direct_plan_json 在运行时真正生效

背景：凡越 av55 把「专家模式导播方案」存成 SpeechConfig.direct_plan_json（11 模块），
但此前**只有配置、AI 运行时零消费** —— 定时逼单不自动播、进人没人欢迎、点赞/关注/礼物
只有落库不播音。这是整条开播链路要重做的根源。

本模块接线在 8888 barrage_listener 里，把方案里的自动化模块在弹幕运行时真正执行：

  事件驱动（WS 收到互动就触发）：
    welcome 进入欢迎   ← 采集端上报 enter(MemberMessage)
    like   点赞反馈
    follow 关注反馈
    gift   礼物反馈
    chat   弹幕互动：chat_keywords 命中用固定回复直读（省 LLM）；chat_blockwords 命中静默屏蔽；
           （观众普通问句仍走现有 barrage_listener 的 LLM 人设链路，两套并存不冲突）
  时间驱动（后台 loop 每 10s 扫）：
    timer 定时逼单（按 interval 循环播模板）
    timeAnnounce 随机报时（min~max 随机间隔报当前时间）
    idle 防冷场（复用 carousel_loop 的冷场讲品；这里仅当设备**没配轮播商品**时播一句暖场话术，
         避免与 carousel 双重触发 —— 见 _idle_needs_fallback）

核心约定：
  1) **pause 软开关**（device.live_paused）：true 时除手动指挥(manual)外所有 AI 播报跳过，
     但弹幕/礼物/关注/进入照常采集落库展示 —— 直播间在线但不主动播报。
  2) **模板即话术，零 LLM 优先**：welcome/like/follow/gift/timer 的模板 + {变量} 替换直接 TTS；
     generated 类型条目由 generate_speech_config 阶段扩展为文本后仍是直读，运行时不再调 LLM。
     （若要 generated 实时 LLM 扩写，成本高且难控，暂不做，配置生成器已负责扩写。）
  3) **发声冷却**：每设备最近一次 AI 播音后 dedup_interval 秒内，非 LLM 的互动模板不重复轰炸
     （基础设置去重）。各互动模块用内存时间戳做去抖。
  4) **防御式**：任一模块异常只记日志，不影响其它模块与主弹幕链路。
  5) 各模块开关/间隔/模板全部读 plan；无方案默认禁用对应行为（load_plan 兜底为默认方案）。

只含可复用函数 + 一个后台 loop；WS 事件入口在 barrage_listener.barrage_ws 里转发。
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime
from typing import Optional

_log = logging.getLogger("director")

# ============================================================
# 方案读取 / pause
# ============================================================

def load_plan(db, device_id: int) -> dict:
    """按 device_id 取 SpeechConfig.direct_plan_json → 解码完整方案。无则默认方案，绝不抛。"""
    try:
        from app.models import SpeechConfig
        from app.services.speech_config_plan import decode_plan
        cfg = db.query(SpeechConfig).filter_by(device_id=device_id).first()
        return decode_plan(cfg.direct_plan_json if cfg else None)
    except Exception as e:
        _log.warning(f"[director] load_plan failed device={device_id}: {e}")
        return {}


def is_paused(db, device_id: int) -> bool:
    """读取暂停播报软开关。8888/8000 共用 SQLite 卷，直查 DB 即时生效。"""
    try:
        from app.models import Device
        dev = db.query(Device).filter_by(id=device_id).first()
        return bool(getattr(dev, "live_paused", False))
    except Exception:
        return False


# ============================================================
# 播音核心（pause gate → 合规 → 设备在线 → 推 TTS → 落库）
# ============================================================

async def speak(db, dev, text: str, *, module: str = "reply",
                msg_type: str = "reply", bypass_pause: bool = False) -> dict:
    """让设备播一段话并落一条 reply。manual(老板说)可 bypass_pause。

    返回 {"spoke": bool, "delivered": bool, "reason": str}。
    """
    text = (text or "").strip()
    mac = (dev.mac or getattr(dev, "device_id", "") or "")
    if not text or not mac:
        return {"spoke": False, "delivered": False, "reason": "empty_text_or_mac"}
    # pause gate（manual 例外）
    if not bypass_pause and is_paused(db, dev.id):
        _log.info(f"[director] paused skip module={module} device={dev.id}")
        return {"spoke": False, "delivered": False, "reason": "paused"}
    # av69 live_mode 兜底：只有直播间处于 AI 直播(auto)才值得推 TTS。
    # 各调用方（barrage/director_loop/carousel_loop）虽然已 gate，但以防内存态滞后，
    # 在真正推 TTS 前用 dev.live_mode 再拦一道 —— 已下播(off)直接丢弃，不排队不连播。
    if getattr(dev, "live_mode", "off") != "auto":
        _log.info(
            f"[director] not_live skip module={module} device={dev.id} "
            f"live_mode={getattr(dev, 'live_mode', 'off')!r}")
        return {"spoke": False, "delivered": False, "reason": "not_live"}
    # 设备在线
    online = True
    try:
        from app.services.barrage_listener import _is_device_online
        online = await _is_device_online(mac)
    except Exception:
        online = True
    if not online:
        return {"spoke": False, "delivered": False, "reason": "device_offline"}
    # 合规红线
    try:
        from app.services import compliance
        if compliance.has_violation(text):
            _log.warning(f"[director] COMPLIANCE blocked module={module} device={dev.id} text={text[:60]!r}")
            return {"spoke": False, "delivered": False, "reason": "compliance"}
    except Exception:
        pass
    # 推 TTS
    voice = None
    try:
        from app.services.tts_voices import resolve_device_voice
        voice = resolve_device_voice(db, dev)
    except Exception:
        pass
    try:
        from app.services.barrage_listener import _push_tts_to_device
        sp = await _push_tts_to_device(mac, text, session_id=0, ref_msg_id=0, voice=voice)
    except Exception as e:
        _log.warning(f"[director] push tts failed device={dev.id}: {e}")
        sp = {"delivered": False, "reason": "exception"}
    # 落库
    try:
        from app.models import LiveDialogSession, LiveDialogMessage
        sess = (
            db.query(LiveDialogSession)
            .filter_by(device_id=dev.id, closed_at=None)
            .order_by(LiveDialogSession.id.desc())
            .first()
        )
        if not sess:
            sess = LiveDialogSession(
                device_id=dev.id, customer_id=dev.customer_id,
                room_id=getattr(dev, "live_room_id", "") or "")
            db.add(sess)
            db.flush()
        db.add(LiveDialogMessage(
            session_id=sess.id, msg_type=msg_type, direction="out", user_nick="AI",
            content=text,
            error=None if sp.get("delivered") else f"tts_{sp.get('reason', 'fail')}"))
        sess.reply_count = (sess.reply_count or 0) + 1
        sess.last_active_at = datetime.utcnow()
        dev.live_last_msg_at = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
        _log.exception(f"[director] record failed device={dev.id}")
    return {"spoke": True, "delivered": bool(sp.get("delivered")), "reason": sp.get("reason", "ok")}


# ============================================================
# 互动模板生成（welcome/like/follow/gift）—— 事件驱动
# ============================================================

# 每设备互动去抖（module+user -> 上次触发 epoch）
_interact_ts: dict[tuple[int, str, str], float] = {}

def _render_vars(text: str, vars_: dict) -> str:
    for k, v in vars_.items():
        if v is None:
            continue
        text = text.replace("{" + k + "}", str(v))
    return text


def _pick_and_render(templates, sequential: bool, cursor_key: str, vars_: dict):
    """兼容旧接口：只返回文本。需要区分 固定/生成 类型时用 _pick_entry。"""
    text, _tp = _pick_entry(templates, sequential, cursor_key, vars_)
    return text


def _pick_entry(templates, sequential: bool, cursor_key: str, vars_: dict):
    """选一条模板并渲染变量。返回 (text, type)；type='generated' 表示 AI 提纲（参考站语义：
    固定=照读，生成=运行时 LLM 扩写成完整话术，对齐 mishihuaji 截图 2026-09-04）。"""
    if not templates:
        return None, None
    if sequential:
        idx = _cursor.setdefault(cursor_key, 0) % len(templates)
        _cursor[cursor_key] = idx + 1
        tpl = templates[idx]
    else:
        tpl = random.choice(templates)
    tp = None
    if isinstance(tpl, dict):
        tp = tpl.get("type")
        tpl = tpl.get("text", "")
    return _render_vars(tpl, vars_), tp


# generated 提纲扩写缓存：(device_id, 提纲) -> 扩写结果（同一提纲不重复烧 LLM）
_gen_cache: dict[tuple, str] = {}


async def _expand_generated(db, dev, outline: str) -> str:
    """把「生成」型提纲实时扩写成完整口语话术（对齐参考站 generated 语义）。
    LLM 失败/超时 → 回退直读提纲原文，绝不哑火。"""
    if not outline or len(outline) > 100:
        return outline  # 太长的多半已是完整话术，直接读
    ck = (dev.id, outline)
    if ck in _gen_cache:
        return _gen_cache[ck]
    try:
        import asyncio as _aio
        from app.services.llm import call_llm
        from app.models import SpeechConfig
        cfg = db.query(SpeechConfig).filter_by(device_id=dev.id, status="done").first()
        persona = (cfg.persona_prompt if cfg else "") or ""
        sys_p = (persona + "\n\n你是带货主播，把给定的【话术提纲】即兴扩写成 1-2 句口语化完整话术，"
                 "直接输出正文，不要任何解释、引号或前缀，总长不超过 80 字。"
                 "合规红线：全文不得出现极限词/绝对化/医疗功效词（如 最、绝对、唯一、顶级、最佳、"
                 "治愈、治疗、根治、万能、百分百 等），否则会被系统整条拦截导致冷场，用日常表达替代。"
                 # av98：虚构紧迫感 + 身份开场复读（与 role_prompts._SELLING_RULES_ZH 第 5/6 条同口径）
                 "严禁编造任何无法核实的具体数字：库存剩余量（库存最后几十单/仅剩 5 件/只剩最后 3 份）、"
                 "已售销量（卖掉 800 单/卖了上万件）、倒计时与限时（3 分钟恢复原价/今天最后一天/倒计时最后 10 秒）、"
                 "名额（只剩 2 个名额），也不要说「手慢无」「抢光了」「马上就没货了」这类催抢喊话；"
                 "促单只讲真实价格、真实优惠、商品卖点与售后政策。"
                 "另外：身份信息不是每次发言的开头，禁止用「我是XX」「我是XX官方正品」「我在直播间给大家带了N款产品」"
                 "这类自我介绍起头，直接从商品卖点或观众关心的问题切入。")
        # av85：话术扩写=「生成话术」语义 → 关思考(av81) + 放大超时(av74/av85)。
        # qwen3.7-flash 推理模型默认开思考吞 token 且默认 timeout=30 会 Read timed out，
        # 不显式覆盖会把 `[LLM 异常...]` 当正文真口播给观众（Bug A 根因）。
        result = await _aio.to_thread(
            call_llm, db, dev.customer_id, dev.id, f"话术提纲：{outline}", system_prompt=sys_p,
            timeout=180, disable_thinking=True,
        )
        # av71/av85：call_llm 真实失败不抛异常，而是把 `[LLM 异常：{provider}] {err}` 塞进 text。
        # 必须识别前缀当失败 → 回退直读提纲，绝不把报错串当扩写正文念给观众。
        if not result.text or result.text.strip().startswith("[LLM 异常"):
            return outline
        out = (result.text or "").strip().strip('"“”「」').splitlines()[0] if result.text else ""
        if out and len(out) <= 120:
            _gen_cache[ck] = out
            if len(_gen_cache) > 500:
                _gen_cache.pop(next(iter(_gen_cache)))
            return out
    except Exception as e:
        _log.warning(f"[director] expand generated fail device={dev.id}: {e}")
    return outline


_cursor: dict[str, int] = {}


async def _maybe_speak(db, dev, plan, module: str, interval_key: str, interval_default: int,
                       templates, sequential, cursor_key, vars_, user_key: str):
    """互动模块统一入口：开关 → 去抖(dedup) → 播音。interval=0 则不去抖（欢迎进人可能连续）。"""
    if not plan.get(f"{module}_enabled", True) or not templates:
        return
    # 昵称跳过规则（基础设置）
    nick = vars_.get("name") or ""
    if plan.get("skip_numeric_names") and nick.isdigit():
        return
    if plan.get("skip_star_names") and nick and ("*" in nick or "★" in nick):
        return
    dedup = int(plan.get("dedup_interval", 120) or 120)
    key = (dev.id, module, user_key or nick)
    last = _interact_ts.get(key, 0.0)
    from time import time as _t
    if dedup > 0 and _t() - last < dedup:
        return  # 去重窗口内不重复对同一用户轰炸
    text = _pick_and_render(templates, sequential, cursor_key, vars_)
    if not text:
        return
    _interact_ts[key] = _t()
    await speak(db, dev, text, module=module)


async def on_enter(db, dev, plan, user_nick: str, user_id: str = ""):
    """进入欢迎。由采集端上报 enter 触发。"""
    await _maybe_speak(db, dev, plan, "welcome", "welcome_interval", 3,
                       plan.get("welcome_templates"), plan.get("welcome_sequential", False),
                       "welcome", {"name": user_nick}, f"w:{user_nick}")


async def on_like(db, dev, plan, user_nick: str, like_cnt: int, user_id: str = ""):
    await _maybe_speak(db, dev, plan, "like", "like_reply_interval", 5,
                       plan.get("like_templates"), plan.get("like_sequential", False),
                       "like", {"name": user_nick, "like_cnt": like_cnt}, f"l:{user_nick}")


async def on_follow(db, dev, plan, user_nick: str, user_id: str = ""):
    await _maybe_speak(db, dev, plan, "follow", "follow_reply_interval", 5,
                       plan.get("follow_templates"), plan.get("follow_sequential", False),
                       "follow", {"name": user_nick}, f"f:{user_nick}")


async def on_gift(db, dev, plan, user_nick: str, gift_name: str, gift_count: int, user_id: str = ""):
    # 参考站礼物模板变量为 {gift_cnt}（2026-09-04 导出 JSON 实锤），兼容旧 {gift_count}
    await _maybe_speak(db, dev, plan, "gift", "gift_reply_interval", 10,
                       plan.get("gift_templates"), plan.get("gift_sequential", False),
                       "gift", {"name": user_nick, "gift_name": gift_name,
                                "gift_cnt": gift_count, "gift_count": gift_count},
                       f"g:{user_nick}")


# ============================================================
# 弹幕互动 chat：关键词直回 / 屏蔽词过滤
# ============================================================

def chat_should_block(plan, content: str) -> str | None:
    """返回命中的屏蔽词（应静默丢弃），否则 None。命中 chat_blockwords 子串。"""
    if not content:
        return None
    for bw in plan.get("chat_blockwords") or []:
        w = bw.get("word") if isinstance(bw, dict) else bw
        if w and w in content:
            return w
    return None


def chat_keyword_reply(plan, content: str) -> str | None:
    """弹幕命中关键词 → 返回应直读的固定回复文本；否则 None（走 LLM）。"""
    for it in plan.get("chat_keywords") or []:
        if not isinstance(it, dict):
            continue
        kw = it.get("keyword") or ""
        if kw and kw in content:
            return it.get("reply")
    return None


# ============================================================
# 时间驱动 loop：timer 定时逼单 / timeAnnounce 随机报时 / idle 防冷场兜底
# ============================================================

# 内存记录各设备 timer/报时 最近触发 epoch（进程重启归零可接受）
_last_timer: dict[int, float] = {}
_last_announce: dict[int, float] = {}

# av83：开播即开场去重窗口。真实双触发间隔仅 ~1.2s（broadcast_start 主动开场 与 设备 ready 自动开场
# 在 8888 /admin/open-line 汇聚，见 director.speak_open_line），设 5s 兜住但不误杀"设备中途掉线重连"
# 的正常重开（间隔远大于 5s）。进程重启归零可接受。
_OPEN_LINE_DEDUP_SECS = 5.0
_last_open_line_ts: dict[int, float] = {}


def _idle_needs_fallback(db, dev) -> bool:
    """idle 兜底条件：设备**没配轮播商品**时才由本模块播暖场话术，否则交给 carousel_loop 讲品。"""
    try:
        return not (getattr(dev, "carousel_product_ids", None) or "").strip()
    except Exception:
        return True


def _fmt_time_announce() -> str:
    now = datetime.now()
    return f"现在时间是 {now.hour} 点 {now.minute} 分。"


async def director_loop():
    """每 10s 扫一遍 auto 设备：到点触发 timer / time_announce / idle(兜底)。

    每设备一轮只播最高优先级待触发模块（timer85 / timeAnnounce82 / idle 低），防抢话。
    pause 设备跳过主动播报。
    """
    from time import time as _t
    from app.models import Device
    _log.info("[director] loop started")
    while True:
        try:
            await asyncio.sleep(10)
            db = None
            try:
                from app.db import SessionLocal
                db = SessionLocal()
                devs = db.query(Device).filter(Device.live_mode == "auto").all()
                for dev in devs:
                    try:
                        # ★ 需求22：算力到期自动停播（账号级）。到期 → 下播(off)+关会话+提示，跳过播音
                        if _expired_auto_stop(db, dev):
                            continue
                        # ★ 需求29：今日直播时长用尽 → 同样强制下播（与"到期"是两个独立闸门）
                        if _daily_limit_auto_stop(db, dev):
                            continue
                        if is_paused(db, dev.id):
                            continue
                        plan = load_plan(db, dev.id)
                        if not plan:
                            continue
                        now = _t()
                        cands = []  # (priority, coro)

                        # --- timer 定时逼单 ---
                        if plan.get("timer_enabled") and plan.get("timer_templates"):
                            interval = int(plan.get("timer_interval", 180) or 180)
                            last = _last_timer.get(dev.id, 0.0)
                            if now - last >= interval:
                                txt, tp = _pick_entry(plan.get("timer_templates"),
                                                      plan.get("timer_sequential", False),
                                                      "timer", {})
                                if txt:
                                    if tp == "generated":
                                        txt = await _expand_generated(db, dev, txt)
                                    cands.append((int(plan.get("module_priorities", {}).get("timer", 85)),
                                                  _speak_scheduled(db, dev, "timer", txt)))

                        # --- timeAnnounce 随机报时 ---
                        if plan.get("time_announce_enabled"):
                            lo = int(plan.get("time_announce_min_interval", 300) or 300)
                            hi = int(plan.get("time_announce_max_interval", 600) or 600)
                            last = _last_announce.get(dev.id, 0.0)
                            span = now - last
                            if span >= hi or (span >= lo and random.random() < (span - lo) / max(1, hi - lo)):
                                cands.append((int(plan.get("module_priorities", {}).get("time_announce", 90)),
                                              _speak_scheduled(db, dev, "time_announce", _fmt_time_announce())))

                        # --- idle 防冷场（兜底：没配轮播商品才播）---
                        if (plan.get("idle_enabled") and plan.get("idle_templates")
                                and _idle_needs_fallback(db, dev)):
                            try:
                                from app.models import LiveDialogSession, LiveDialogMessage
                                sess = (db.query(LiveDialogSession)
                                        .filter_by(device_id=dev.id, closed_at=None)
                                        .order_by(LiveDialogSession.id.desc()).first())
                                if sess:
                                    last_msg = (db.query(LiveDialogMessage)
                                                .filter_by(session_id=sess.id)
                                                .order_by(LiveDialogMessage.id.desc()).first())
                                    last_ts = (last_msg.created_at if last_msg and last_msg.created_at
                                               else dev.live_started_at)
                                else:
                                    last_ts = dev.live_last_msg_at or dev.live_started_at
                                idle_secs = (datetime.utcnow() - last_ts).total_seconds() if last_ts else 9999
                                if idle_secs >= int(plan.get("idle_interval", 60) or 60):
                                    txt, tp = _pick_entry(plan.get("idle_templates"),
                                                           plan.get("idle_sequential", False),
                                                           "idle", {})
                                    if txt:
                                        if tp == "generated":
                                            txt = await _expand_generated(db, dev, txt)
                                        cands.append((int(plan.get("module_priorities", {}).get("idle", 30)),
                                                      _speak_scheduled(db, dev, "idle", txt)))
                            except Exception as e:
                                _log.warning(f"[director] idle check device={dev.id}: {e}")

                        if cands:
                            cands.sort(key=lambda x: x[0], reverse=True)
                            # cands 存的是协程对象(未 await 的 _speak_scheduled(...))，直接 await，不能加 ()
                            await cands[0][1]
                    except Exception as e:
                        _log.warning(f"[director] device={dev.id} round failed: {e}")
                        continue
            finally:
                if db:
                    db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("[director] loop error")
            await asyncio.sleep(10)


def _expired_auto_stop(db, dev) -> bool:
    """算力到期自动停播（需求22）：客户账号算力已过期且设备仍 live_mode==auto → 强制下播。

    8888 进程与 8000 共用 SQLite 卷，直接改 DB 即时对前端生效：
    live_mode→off（director/carousel 不再主动播报）、复位暂停、关会话并落一条停播提示。
    返回 True=已停播（本设备本轮跳过播音），False=算力有效无需干预。
    """
    try:
        if getattr(dev, "customer_id", None) is None:
            return False
        from app.models import Customer, LiveDialogSession, LiveDialogMessage
        from app.services.compute_power import has_active_compute
        c = db.query(Customer).filter_by(id=dev.customer_id).first()
        if not c:
            return False
        if has_active_compute(db, c.id):
            return False
        # 到期：下播
        dev.live_mode = "off"
        dev.live_paused = False
        # 在仍开放的会话里落一条停播提示再关闭
        try:
            sess = (db.query(LiveDialogSession)
                    .filter_by(device_id=dev.id, closed_at=None)
                    .order_by(LiveDialogSession.id.desc()).first())
            if sess:
                db.add(LiveDialogMessage(
                    session_id=sess.id, msg_type="system", direction="out",
                    user_nick="系统", content="⏹ AI 直播算力已到期，已自动停播。请到「设备管理」激活新算力码后重新开播。"))
                sess.closed_at = datetime.utcnow()
        except Exception:
            db.rollback()
        db.commit()
        _log.warning(f"[director] compute expired -> auto stop device={dev.id} mac={dev.mac}")
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        _log.exception(f"[director] expired auto stop failed device={getattr(dev, 'id', None)}")
        return False


def _daily_limit_auto_stop(db, dev) -> bool:
    """当日直播时长用尽自动停播（需求29）：账号设了每日限时且今天已播满 → 强制下播。

    与 `_expired_auto_stop` 的分工（两个**独立**闸门，任一命中都下播）：
      · 到期停播管「这个账号有没有买算力」
      · 这里管「今天还能播多久」

    到点后当天不能再开播（开播台另有拦截，见 client.broadcast_start / speech_config_go_live），
    次日北京时间 0 点自动重置（口径在 compute_power.bj_day_start_utc）。
    返回 True=已停播（本设备本轮跳过播音）。
    """
    try:
        if getattr(dev, "customer_id", None) is None:
            return False
        from app.services.compute_power import daily_limit_state, daily_limit_exhausted
        # 快路径：绝大多数客户没设每日限时，这里直接 False，不产生场次查询
        if not daily_limit_exhausted(db, dev.customer_id):
            return False
        st = daily_limit_state(db, dev.customer_id)
        from app.models import LiveDialogSession, LiveDialogMessage
        # 限时用尽：下播
        dev.live_mode = "off"
        dev.live_paused = False
        try:
            sess = (db.query(LiveDialogSession)
                    .filter_by(device_id=dev.id, closed_at=None)
                    .order_by(LiveDialogSession.id.desc()).first())
            if sess:
                db.add(LiveDialogMessage(
                    session_id=sess.id, msg_type="system", direction="out",
                    user_nick="系统",
                    content=(f"⏹ 今日直播时长已达上限（{st['limit_hours']} 小时），已自动停播。"
                             f"明天可继续开播。")))
                sess.closed_at = datetime.utcnow()
        except Exception:
            db.rollback()
        db.commit()
        _log.warning(f"[director] daily limit reached -> auto stop device={dev.id} mac={dev.mac} "
                     f"limit={st['limit_hours']}h used={st['used_hours']}h")
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        _log.exception(f"[director] daily limit auto stop failed device={getattr(dev, 'id', None)}")
        return False


async def _speak_scheduled(db, dev, module: str, text: str):
    """定时/报时/防冷场通用播音：播完刷新 live_last_msg_at 防连环。"""
    if module == "timer":
        from time import time as _t
        _last_timer[dev.id] = _t()
    elif module == "time_announce":
        from time import time as _t
        _last_announce[dev.id] = _t()
    await speak(db, dev, text, module=module)
    dev.live_last_msg_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:
        db.rollback()


# ============================================================
# 开播即开场（复刻参考站"开始导播→立即推开场话术"）
# ============================================================

def get_open_line_text(db, dev) -> str:
    """取开场文案：定时逼单首条 > 防冷场首条 > 通用开场。无可用则返回 ""。

    只负责取文案（纯函数语义，可在 8000/8888 任意进程调用）；播音由 speak_open_line 做，
    必须跑在 8888 导播进程，以正确刷新 _last_timer 防止与 director_loop 周期重复。
    """
    try:
        if dev is None or getattr(dev, "id", None) is None:
            return ""
        plan = load_plan(db, dev.id)
        text = ""
        try:
            if plan.get("timer_enabled") and plan.get("timer_templates"):
                text = plan["timer_templates"][0].get("text", "") if isinstance(
                    plan["timer_templates"][0], dict) else str(plan["timer_templates"][0])
        except Exception:
            text = ""
        if not text:
            try:
                if plan.get("idle_templates"):
                    text = plan["idle_templates"][0].get("text", "") if isinstance(
                        plan["idle_templates"][0], dict) else str(plan["idle_templates"][0])
            except Exception:
                text = ""
        if not text:
            text = "欢迎来到直播间，主播已上线，需要的家人们抓紧看看～"
        # 剔除 {变量}（开场无观众上下文，防残留占位符）
        import re as _re
        text = _re.sub(r"\{[^}]*\}", "", text).strip()
        return text
    except Exception as e:
        _log.warning(f"[director] get_open_line_text device={getattr(dev, 'id', None)} failed: {e}")
        return ""


async def speak_open_line(db, dev) -> bool:
    """开播即开场 —— 必须在导播引擎(8888)进程内调用。

    播 plan 首条定时话术作开场，并刷新 _last_timer[dev.id]：
    director_loop 的周期 timer 因此知道"开场已播过一次"，要再过 timer_interval(默认180s)
    才播下一条 → 开场只播一遍，不与周期重复。设备离线静默跳过。
    复用 _speak_scheduled(db, dev, "timer", text)：播音 + 落库 + 更新 live_last_msg_at + 计时。

    av83：开场去重。同一设备在一次开播里可能被两个源头连续触发 open-line：
      · broadcast_start 走免人工拉起(control send start)后主动调本函数；
      · 设备主 WS 连上后 _on_device_ready(live_mode==auto) 又通知 open-line。
    两者间隔 ~1.2s，汇聚在本函数。开头做短窗口去重(_OPEN_LINE_DEDUP_SECS)：
    距上次本设备开场不足窗口 → 跳过并记日志，避免同一句开场连播两遍。
    """
    try:
        if dev is None or getattr(dev, "mac", None) is None:
            return False
        from time import time as _t
        _now = _t()
        _last = _last_open_line_ts.get(dev.id, 0.0)
        if _now - _last < _OPEN_LINE_DEDUP_SECS:
            _log.info(
                "[director] open-line dedup device=%s skip (%.1fs < %.0fs)",
                dev.id, _now - _last, _OPEN_LINE_DEDUP_SECS,
            )
            return False
        # 设备在线检查交给 speak() 内部的 _is_device_online（跨进程 HTTP 查 8000，
        # 8888 进程同样可用）。不能查本地 device_manager 单例——它只注册在 8000 进程，
        # 在 8888 进程里永远是空，会导致开场永远判定离线。
        text = get_open_line_text(db, dev)
        if not text:
            return False
        # module="timer"：统一刷新 _last_timer，让 director_loop 从开场后重新计时周期
        await _speak_scheduled(db, dev, "timer", text)
        _last_open_line_ts[dev.id] = _t()  # 成功播音后才登记，失败不占去重窗口
        return True
    except Exception as e:
        _log.warning(f"[director] speak_open_line device={getattr(dev, 'id', None)} failed: {e}")
        return False
    except Exception as e:
        _log.warning(f"[director] speak_open_line device={getattr(dev, 'id', None)} failed: {e}")
        return False
