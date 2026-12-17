# -*- coding: utf-8 -*-
"""导播方案（direct_plan）· 按客户填写信息构造针对性话术（2026-09-04 晚重构）

2026-09-04 晚已登录参考站（maihuoji.cn）用三种销售模式（商品零售/本地服务/
无商品）各真实生成一次并「导出配置」，拿到三份权威 JSON（存于项目
ref_maihuoji/ 目录）。比对结论：

  - 一键生成只产出 timer_templates（固定 5 条=2 固定成品+3 生成指令）、
    idle_templates（10-20 条=生成指令为主+2 条固定成品）、chat_keywords
    （固定 5 条 fixed，关键词按模式变化）、persona_prompt（4 段/3 段结构）
  - welcome/like/follow/gift/chat_template/manual 是系统默认值（三份导出
    完全一致），生成不改动 —— 这些由 speech_config_plan 默认值承担
  - 生成话术（generated）= 简短指令（≤80 字），运行时由 director LLM 扩写；
    固定话术（fixed）= 完整成品照读（≤200 字）
  - 生成后 timer_enabled=False / time_announce_enabled=False / idle 等 true

凡越落地：本模块为本地确定性引擎，按同样结构产出（LLM 失败时兜底；
LLM 成功时其 direct_plan 经 _normalize_llm_plan 后作为 patch 覆盖本地结果）。
"""
from __future__ import annotations

import json
import re
from typing import Optional

from app.services.speech_config_plan import (
    default_plan_export,
    merge_plan,
)
from app.services.compliance import mask_text

_FIXED_MAX = 200    # 固定话术上限（参考站实测）
_GEN_MAX = 80       # 生成话术上限（参考站实测）
_VAR_RE = re.compile(r"\{(\w+)\}")
_TIME_WORDS_RE = re.compile(r"几点|几点钟|几点了|播报时间|现在时间|当前时间|什么时间|什么时候|报时|整点|准点|现在是")


def _clean(text: str, max_len: int = _FIXED_MAX) -> str:
    """合规打码 + 截断到 max_len。去掉残留 {变量} 与时间词（避免校验拦截）。"""
    if not text:
        return ""
    out = mask_text(text)
    out = _VAR_RE.sub("", out)
    out = _TIME_WORDS_RE.sub("", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out[:max_len]


def _fx(text: str) -> dict:
    """一条固定话术（成品照读，≤200）。"""
    return {"type": "fixed", "text": _clean(text)}


def _gn(text: str) -> dict:
    """一条生成话术（AI 指令提纲，≤80）。"""
    return {"type": "generated", "text": _clean(text, _GEN_MAX)}


def _clipped(seq, cap: int):
    out = []
    for x in seq:
        if not x:
            continue
        out.append(x)
        if len(out) >= cap:
            break
    return out


# ============================================================
# 三种销售模式：按参考站导出结构产出
# ============================================================

def _retail_plan(ctx) -> dict:
    pname = ctx["product_name"] or "本场好物"
    sp = ctx["selling_points"] or ""
    price = ctx.get("price1") or ""
    promo = ctx.get("promo1") or ""
    afs = ctx["after_sales_text"] or "售后无忧"

    sp_pts = [s for s in re.split(r"[；;，,。\n]", sp) if s.strip()][:4] or ["性价比高", "品质有保障"]
    price_seg = f"{pname}{('，' + price) if price else ''}"
    promo_seg = promo or "直播间专享价"

    # 定时逼单 5 条 = 2 固定成品 + 3 生成指令（参考站导出结构）
    timer = [
        _fx(f"{price_seg}。{promo_seg}，这个价格在别处很难见到。喜欢的朋友别犹豫，现在下单还来得及，拍一号链接就能带走。"),
        _gn(f"算一笔账，把{pname}的价格和外面对比，突出今天{promo_seg}有多划算"),
        _gn("描述一下收到货开箱时的场景感，强调实物比图片更惊喜，引导下单"),
        _gn("针对还在犹豫的观众，抛一个选择理由（自用/送人都合适），推动拍下"),
        _fx(f"一号链接{pname}，{promo_seg}正在进行中。需要的朋友可以看看，拍下后我们尽快安排发货，{afs}兜底，有任何问题在公屏上说，我在线处理。"),
    ]
    # 防冷场 10 条 = 8 生成指令 + 2 固定成品
    idle = [
        _gn(f"聊聊{pname}的核心卖点「{sp_pts[0]}」，展开讲讲为什么值得买"),
        _gn("问问大家平时使用同类产品的困扰，引出本商品的解决方案"),
        _gn(f"从工艺/原料角度讲讲{pname}为什么品质有保障"),
        _gn("描述一个典型使用场景，让观众代入感受"),
        _gn(f"把{pname}和市面同类产品做个对比，突出差异化优势"),
        _gn("讲讲售后保障政策，打消下单顾虑"),
        _gn("抛个互动问题：大家更看重价格还是品质？引导弹幕"),
        _gn("说说适合送什么人，扩展送礼场景"),
        _fx(f"刚进来的朋友可能刚打开直播间，再介绍一下：今天带来的是{pname}{('，' + price) if price else ''}。{sp_pts[0] if sp_pts else '品质有保障'}，想了解的把问题打在公屏上，看到都会回。"),
        _fx(f"很多朋友问怎么买：直接点下方小黄车一号链接就能拍，{promo_seg}，拍下后{afs}，有任何问题直播间说，我在线处理。"),
    ]
    # 关键词回复 5 条 fixed（参考站关键词风格：多少钱/质量怎么样/规格/怎么用/哪里产）
    chat_keywords = [
        {"type": "fixed", "keyword": "多少钱", "reply": _clean(f"{pname}{('，' + price) if price else '，价格看链接'}，现在{promo_seg}，算下来非常划算，直接拍一号链接就行。")},
        {"type": "fixed", "keyword": "质量怎么样", "reply": _clean(f"{sp_pts[0] if sp_pts else '品质有保障'}，{afs}，收到不满意可以退，放心试。")},
        {"type": "fixed", "keyword": "规格", "reply": _clean(f"{pname}的规格、价格都写在链接详情页里，点开一号链接就能看到，{promo_seg}。")},
        {"type": "fixed", "keyword": "怎么用", "reply": _clean(f"收到{pname}后按详情页说明使用就可以，有不确定的随时回来问我，我看到都会讲。")},
        {"type": "fixed", "keyword": "哪里产的", "reply": _clean(f"产地信息在链接详情页写得很清楚，正品保障，{afs}，放心拍。")},
    ]
    return {
        "product_name": pname,
        "timer_templates": timer,
        "idle_templates": idle,
        "chat_keywords": chat_keywords,
    }


def _local_plan(ctx) -> dict:
    role = ctx["role_name"] or "门店"
    pkg = ctx.get("package1") or "到店服务"
    addr = ctx["store_address"] or "门店详询客服"
    hours = ctx["business_hours"] or "营业时间详询客服"
    svc = ctx["svc"] or "到店核销"
    price = ctx.get("price1") or ""
    promo = ctx.get("promo1") or ""
    sp = ctx["selling_points"] or "本地优质服务"
    price_seg = f"{pkg}{('团购价' + price) if price else ''}"
    promo_seg = f"，{promo}" if promo else ""

    timer = [
        _fx(f"想放松的朋友看过来，咱们家{price_seg}现在很划算{promo_seg}。就在{addr}，{hours}营业，{svc}，下班顺路来体验一下，比在家躺着舒服多了。"),
        _gn(f"对比一下外面同类服务的价格，算算咱们{pkg}省了多少，强调技师专业性"),
        _gn("描述一下忙碌一天后到店放松、疲惫消散的感受，引导观众想象体验"),
        _gn("针对犹豫不决的用户，指出长期劳累的影响，强调现在下单享受低价"),
        _fx(f"很多朋友问怎么预约，特别简单：直播间拍下{pkg}，到店出示给前台核销就行。我们{hours}营业，地址{addr}，主打一个方便省心。"),
    ]
    idle = [
        _gn("聊聊咱们店的环境细节，比如卫生消毒、设施舒适度，建立信任感"),
        _gn("问问大家平时工作累不累，最想通过什么方式缓解疲劳，引导弹幕"),
        _fx(f"新来的朋友可能不知道咱们家在哪：我们在{addr}，交通很方便。门口好停车，来了直接进店，前台会安排接待。"),
        _gn(f"从服务流程角度讲讲{pkg}的具体步骤，体现专业度"),
        _gn("说说适合什么样的人群，比如上班族、司机师傅，扩大受众面"),
        _gn("对比一下在家自己弄和到店专业服务的区别，突出人工服务的针对性"),
        _gn("讲讲第一次到店的注意事项，提供贴心建议"),
        _gn("聊聊为什么老顾客复购率高，用口碑背书"),
        _gn("谈谈服务对睡眠/健康的帮助，提供情绪价值"),
        _gn("问问观众希望服务有什么特点，拉近心理距离"),
        _gn("说说店里的卫生标准，一客一换一消毒，让用户放心"),
        _fx(f"营业时间再说一下：{hours}，地址{addr}，{svc}。想来的朋友直播间拍下{pkg}，到店就能安排，不用打电话预约。"),
    ]
    chat_keywords = [
        {"type": "fixed", "keyword": "地址", "reply": _clean(f"咱们店在{addr}，位置很好找，导航搜「{role}」就能到，到了门口直接进来就行。")},
        {"type": "fixed", "keyword": "多少钱", "reply": _clean(f"现在的团购价是{price or '链接里的价格'}一次{promo_seg}，包含全套服务，没有隐形消费，这个价格真的很有竞争力。")},
        {"type": "fixed", "keyword": "营业时间", "reply": _clean(f"我们{hours}营业，白天可以来午休放松，晚上也能来，时间很灵活。")},
        {"type": "fixed", "keyword": "怎么预约", "reply": _clean(f"不用打电话预约，直播间拍下{pkg}，到店告诉前台核销，他们会安排接待，流程很简单。")},
        {"type": "fixed", "keyword": "做什么项目", "reply": _clean(f"主要是{sp}，全套下来体验很完整，技师手法专业，能帮你缓解一天的疲劳。")},
    ]
    return {
        "product_name": pkg,
        "timer_templates": timer,
        "idle_templates": idle,
        "chat_keywords": chat_keywords,
    }


def _noproduct_plan(ctx) -> dict:
    role = ctx["role_name"] or "主播"
    topic = ctx["selling_points"] or "日常互动聊天"

    timer = [
        _fx(f"很多时候我们需要的不是大道理，而是一个愿意倾听的人。{role}就是那个在你疲惫时，静静听你碎碎念的地方。不用伪装坚强，把心事倒出来，心里就轻松了。"),
        _gn(f"拆解一下{role}在深夜独处时的陪伴效果，强调情绪价值"),
        _fx(f"在这里聊天很安全，只给支持不给评判。专业的陪伴氛围经过用心打磨，这种无压力的交流环境，才是真正难得的放松方式。"),
        _gn("对比普通社交软件的无效寒暄，突出这里的深度共情和专注"),
        _fx(f"别总一个人扛着情绪了。今天来{role}的直播间，给自己一个被温柔对待的机会。点个关注常来坐坐，别让等待消耗了你的好心情。"),
    ]
    idle = [
        _gn(f"讲讲{role}直播间的聊天氛围是什么样的，从匹配到开始聊的全过程"),
        _gn("描述一下哪些人群最适合来这里聊聊，比如职场新人或独居青年"),
        _gn("聊聊为什么现在的年轻人越来越需要情感陪伴，结合社会现象"),
        _gn("问问观众平时遇到不开心的事，第一反应是找谁说还是自己憋着"),
        _gn("说说在这里聊完之后，那种卸下防备的轻松感是怎样的"),
        _gn("拿这里和随便找个网友聊天对比，指出专业陪伴的优势"),
        _gn("描述一下当观众讲述烦恼时，主播是如何通过回应提供支持的"),
        _gn("聊聊处理敏感话题时，如何保持边界感和专业性"),
        _gn("问问大家觉得理想的聊天氛围是什么样的，引导互动"),
        _gn(f"说说{role}那些让人会心一笑的趣味瞬间"),
        _gn("描述一下忙碌一天后，打开直播那一刻的心理变化"),
        _gn("问问观众如果有一个完全懂自己的倾听者，最想聊什么话题"),
        _fx(f"直播间里有些朋友可能还在观望，其实聊天很简单，就像老朋友喝杯茶。这里不贩卖焦虑，只提供陪伴。你可以先听听看，感受一下这份难得的宁静。"),
        _fx(f"不管多忙，都别忘了照顾好自己的心情。这里随时在线，不需要客套，点开就能聊，这才是现代人该有的松弛感。"),
    ]
    chat_keywords = [
        {"type": "fixed", "keyword": "是什么", "reply": _clean(f"{role}主打{topic}。主要就是听你分享日常故事，陪你解闷，让你感觉身边有个懂你的朋友。")},
        {"type": "fixed", "keyword": "怎么聊", "reply": _clean("直接在直播间发弹幕就行，主播看到都会回，把你想说的话打在公屏上，我们一起唠。")},
        {"type": "fixed", "keyword": "适合谁", "reply": _clean("特别适合下班后想放松的上班族、深夜容易emo的朋友，或者想找人碎碎念又怕打扰真朋友的你。")},
        {"type": "fixed", "keyword": "有什么效果", "reply": _clean("最大的效果就是情绪释放和心理减压。通过被倾听和被理解，焦虑会减轻，心情会变好，重新充满能量。")},
        {"type": "fixed", "keyword": "收费吗", "reply": _clean("直播间聊天完全免费，想唠嗑的家人随便聊，点个关注常来就行。")},
    ]
    return {
        "product_name": topic,
        "timer_templates": timer,
        "idle_templates": idle,
        "chat_keywords": chat_keywords,
    }


# ============================================================
# 入口：从客户填写信息产出完整 direct_plan
# ============================================================

def build_plan_from_context(
    *,
    sales_mode: str,
    role_name: str = "",
    selling_points: str = "",
    product_links: Optional[list] = None,
    after_sales: str = "",
    custom_after_sales: str = "",
    tone: str = "",
    store_address: str = "",
    business_hours: str = "",
    local_packages: Optional[list] = None,
    local_service_type: str = "",
    patch: Optional[dict] = None,
) -> dict:
    """按客户在智能向导填的信息，产出完整 direct_plan。

    以 default_plan_export()（2026-09-04 晚已按参考站导出 JSON 校准的默认开关/
    间隔/优先级/互动默认模板）为 base，仅覆盖 timer/idle/keywords 话术内容；
    patch 若给（来自 LLM 真实 direct_plan，已经 _normalize_llm_plan 规范化）再 merge。
    """
    mode = sales_mode or "retail"
    product_links = product_links or []
    local_packages = local_packages or []

    price1 = (product_links[0].get("price") if product_links else "") or ""
    promo1 = (product_links[0].get("promo") or product_links[0].get("promotion")
              if product_links else "") or ""
    product_name = ""
    if product_links:
        product_name = (product_links[0].get("name") or "").strip()
    if mode == "local":
        if not product_name:
            first_pkg = local_packages[0] if local_packages else ""
            product_name = (first_pkg.get("name") if isinstance(first_pkg, dict) else str(first_pkg)).strip() or (role_name or "本地服务")
        pkg_line = product_name
    else:
        pkg_line = ""

    after_sales_text = ""
    if after_sales == "custom":
        after_sales_text = custom_after_sales or "售后无忧"
    else:
        from app.services.speech_config_gen import AFTER_SALES_MAP
        after_sales_text = AFTER_SALES_MAP.get(after_sales, "售后无忧")

    ctx = {
        "role_name": role_name,
        "selling_points": selling_points,
        "product_name": product_name,
        "tone": tone or "passionate",
        "price1": price1,
        "promo1": promo1,
        "after_sales_text": after_sales_text,
        "store_address": store_address,
        "business_hours": business_hours,
        "package1": pkg_line,
        "svc": {"store_pickup": "到店核销", "delivery": "支持配送", "both": "到店核销/支持配送"}.get(
            local_service_type, "到店核销"),
    }

    if mode == "local":
        content_patch = _local_plan(ctx)
    elif mode == "no_product":
        content_patch = _noproduct_plan(ctx)
    else:
        content_patch = _retail_plan(ctx)

    base = default_plan_export()
    plan = merge_plan(base, content_patch)
    if patch and isinstance(patch, dict):
        plan = merge_plan(plan, patch)
    return plan


def build_plan_json(**kwargs) -> str:
    """encode 成 JSON 字符串（写 cfg.direct_plan_json 用）。"""
    from app.services.speech_config_plan import encode_plan
    return encode_plan(build_plan_from_context(**kwargs))
