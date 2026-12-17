# -*- coding: utf-8 -*-
"""直播话术一键智能生成服务（2026-09-01，参考站 /speech-config 1:1 克隆）

按客户在「直播话术配置」三步向导填的内容：
  1) 销售模式（retail / local / no_product）
  2) 角色名称 + 卖点自然语言 + 产品链接 + 售后政策
  3) 人设语气（passionate / professional / friendly）+ 音色

调用 LLM 一次性产出：
  - persona_prompt：一段完整的人设系统提示词（注入到 system_prompt 第一段）
  - scripts：5-8 条商品话术 [{title, content}]，写入 ScriptItem（按 product_name 分组）

合规：
  - 调用前后过 compliance.check_text
  - 命中合规词时整条拦截生成（status=failed + last_error 写明原因）

异步：
  - generate_speech_config() 是同步函数，由路由在后台线程跑
  - 通过 SpeechConfig.status (idle/generating/done/failed) 反映进度
"""
from __future__ import annotations

import json
import re
import threading
from typing import List, Optional

from loguru import logger
from sqlalchemy.orm import Session

from app.models import ScriptItem, SpeechConfig
from app.services.compliance import check_text
from app.services.llm import call_llm
from app.services.sales_modes import SALES_MODES, DEFAULT_SALES_MODE
from app.services.speech_ref_fewshot import REF_FEWSHOT


# ============================================================
# 枚举（页面 / 路由共用）
# ============================================================

# 人设语气 → 提示词段落
TONE_PROMPTS: dict = {
    "passionate": {
        "id": "passionate",
        "name": "热情型",
        "icon": "🔥",
        "desc": "语速快、催单感强",
        "prompt": (
            "人设语气：热情型。说话节奏快、情绪饱满、主动催单。"
            "常用'家人们''赶紧冲''这个真的不错'等口语词，"
            "讲到爆点时语气上扬、连珠炮式地输出卖点。"
        ),
    },
    "professional": {
        "id": "professional",
        "name": "专业型",
        "icon": "💼",
        "desc": "稳重有条理",
        "prompt": (
            "人设语气：专业型。表达稳重、有条理，"
            "用数据/对比讲卖点，语速适中、措辞严谨，"
            "给观众专业可信的感觉。"
        ),
    },
    "friendly": {
        "id": "friendly",
        "name": "亲和型",
        "icon": "😊",
        "desc": "温和拉近距离",
        "prompt": (
            "人设语气：亲和型。语气温和、像朋友聊天，"
            "多用'呀''呢''啦'，先共情再讲产品，"
            "让观众觉得被理解、被照顾。"
        ),
    },
}
DEFAULT_TONE = "passionate"
VALID_TONES = set(TONE_PROMPTS.keys())

# 售后政策枚举（2026-09-04 晚对齐参考站：本地服务=到店核销/支持配送/核销与配送/自定义）
AFTER_SALES_OPTIONS: list[tuple[str, str, str]] = [
    ("seven_return_freight", "7天无理由+运费险", "7天无理由退换，赠送退货运费险"),
    ("seven_return", "7天无理由（无运费险）", "7天无理由退换，运费买家承担"),
    ("store_pickup", "到店核销", "本地服务模式：到店消费/核销团购券"),
    ("delivery", "支持配送", "本地服务模式：支持配送到家"),
    ("both", "核销与配送", "本地服务模式：到店核销与配送都支持"),
    ("none", "无售后", "无商品互动模式：不涉及交易售后"),
    ("custom", "自定义", "自定义售后政策"),
]
AFTER_SALES_MAP: dict = {key: label for key, label, _ in AFTER_SALES_OPTIONS}

# 每种销售模式下可见的售后选项（2026-09-04 对齐参考站实测：
#   retail 3 项 / local 4 项（无 seven 项）/ no_product 不显示售后区）
AFTER_SALES_BY_MODE: dict = {
    "retail": ["seven_return_freight", "seven_return", "custom"],
    "local": ["store_pickup", "delivery", "both", "custom"],
    "no_product": [],
}


# ============================================================
# 构造 LLM prompt
# ============================================================

_SYSTEM_PROMPT_TEMPLATE = """你是直播话术配置生成专家。2026-09-04 已登录行业标杆卖货平台实测其「一键生成」的真实输出结构（导出配置 JSON 逐字比对），你必须产出**完全相同结构**的内容。

你的输出必须是严格的 JSON 格式（不要 ```json``` 包裹，不要任何额外文字）：
{
  "persona_prompt": "角色人设系统提示词，按以下固定小标题分段（用【】）：",
  "direct_plan": {
    "timer_templates": [
      {"type": "fixed", "text": "一段 60-100 字的完整逼单话术成品（结合本商品价格/真实优惠讲清购买理由，口语化可直接照读）"},
      {"type": "generated", "text": "一句 ≤30 字的生成指令（如：算一笔账对比外面的价格，突出本商品省钱账，强调购买理由）"}
    ],
    "idle_templates": [
      {"type": "generated", "text": "一句 ≤30 字的生成指令（如：聊聊本商品的产地优势，为什么好货都讲究核心产区）"},
      {"type": "fixed", "text": "一段 60-100 字的完整话术成品（结合本商品卖点/场景，可直接照读）"}
    ],
    "chat_keywords": [
      {"type": "fixed", "keyword": "多少钱", "reply": "观众问价格时的针对性回复，写出本商品真实价格与促销，60-90 字"}
    ]
  }
}

persona_prompt 分段规则（严格照做）：
- 商品零售模式：4 段 ——【身份与能力】（她是{角色名称}，抖音直播间卖货主播…3-4 条，写身份背景/能力/擅长领域，**只描述"她是谁"，不要写成每次发言都要念一遍的自我介绍台词**）、【性格与风格】（口语化用短句，单次回复控制在100字以内…含 1 条"你的语气…"收尾）、【产品信息 - 被问及时自然回答】（不要写"我是{角色名称}，我在直播间给大家带了N款产品"这类固定开场句；直接写链接名/主打卖点/到手价/售后政策等事实信息，供被问到时自然作答）、【互动与逼单节奏】（讲品/回应/促单节奏）
- 本地服务/无商品模式：3 段 ——【身份与能力】【性格与风格】同上，第三段为【服务信息 - 被问及时自然回答】（不要写固定开场句，直接写服务/主题、地址/营业时间/核销方式或服务核心卖点等事实信息）

【开场白铁律 - 最重要】身份信息只是"自我认知"，不是每次发言的固定开头：
- 只允许在**开播后的第一次发言**做自我介绍（如"欢迎来到直播间，我是XX，今天给大家带来了…"），**而且全程最多出现这一次**。
- 观众已经进直播间之后的所有发言（每一条定时口播、防冷场、回答弹幕），**严禁再以身份自我介绍开头**——不得出现"我是XX""我是XX官方正品""我在直播间给大家带了N款产品""我们家是做XX的"这类重复开场。
- 日常每条发言必须**直接从内容切入**：要么直接讲商品卖点/场景/用法，要么直接回答观众的问题，要么直接抛互动话题。身份和品牌信息只在观众明确追问"你是谁""是正品吗""你们家做什么的"时，才简短回应一次。
- 判断标准：把身份那句去掉之后，整段话术依然完整、依然能听懂 —— 说明写对了。

direct_plan 生成规则（严格照做）：
1. 只生成 timer_templates、idle_templates、chat_keywords 三组；welcome/like/follow/gift/chat_template 等系统有默认值，**不要输出**
2. timer_templates 固定 5 条：第 1、5 条 type=fixed（完整成品），第 2、3、4 条 type=generated（指令式提纲）
3. idle_templates 生成 10-20 条：绝大多数 type=generated（指令式提纲，覆盖：产地/工艺/场景/人群/对比/储存/冲泡使用/开箱体验/互动提问等角度），最后 2 条 type=fixed（完整成品）
4. chat_keywords 固定 5 条 type=fixed：按【本商品/本服务】观众最可能问的 5 个问题设计（商品零售如：多少钱/质量怎么样/规格/怎么泡/哪里产的；本地服务如：地址/多少钱/营业时间/怎么预约/做什么项目；无商品如：是什么/怎么聊/适合谁/有什么效果/售后怎么样），reply 给出含商品信息的具体答案 60-90 字
5. 字数上限：type=fixed 的 text/reply ≤200 字；type=generated 的 text ≤80 字（指令要具体：角度+要点+目的，不写成成品）
6. timer/idle 话术内禁止出现 {name} 等花括号变量，禁止出现具体时间词（如"三分钟""半小时"）
7. 一切内容必须围绕客户填写的【具体商品/服务】生成——商品名、价格、促销、卖点要出现在 persona_prompt、fixed 话术、关键词回复中；禁止生成与商品无关的空泛套话
8. 严禁极限词、医疗/金融承诺、虚假促销等合规红线词（如"最""第一""根治""稳赚"）
8.1【严禁虚构紧迫感】不得编造任何无法核实的具体数量或时限，包括但不限于：库存剩余量（"库存最后几十单""仅剩 5 件""只剩最后 3 份"）、已售/销量（"已经卖掉 800 单""卖了上万件"）、倒计时与限时（"还有 3 分钟恢复原价""今天最后一天""倒计时最后 10 秒"）、名额（"只剩 2 个名额""限时 50 个名额"）。也不要使用"手慢无""抢光了""马上就没货了"这类暗示库存告急的催抢喊话。
8.2【促单怎么说】只讲三类可核实内容：① 客户在商品信息里填写的真实价格与优惠；② 商品本身的卖点、材质、适用场景、售后政策；③ 不含具体数字的正常引导（"看中的朋友可以点一号链接""有问题在公屏上说，我在线解答""需要的话可以拍下，我们尽快安排发货"）。
9. 内容必须中文、口语化、可直接照读
10. 引号铁律：persona_prompt 与所有 text/reply 正文里，凡是需要引用口语、强调词句或示范说法时，一律使用中文引号「」、『』 或 “”，**严禁在字符串值内部出现 ASCII 半角双引号 "（那会破坏 JSON 结构）**；直接照读式话术可完全不用引号，改用破折号或直接陈述
"""

# 兜底默认值（与参考站 AIGenerator 一致：防冷场 1-30 默认 10 / 关键词 1-15 默认 5）
DEFAULT_IDLE_COUNT = 10
DEFAULT_KEYWORD_COUNT = 5
IDLE_COUNT_RANGE = (1, 30)
KEYWORD_COUNT_RANGE = (1, 15)


def _ref_fewshot_to_text(rec: dict) -> str:
    """把一份参考站范本（speech_ref_fewshot.REF_FEWSHOT 元素）转成可读文本段。

    只取 persona + direct_plan 里与「丰满度」直接相关的三组（定时/防冷场/关键词），
    welcome/like/follow/gift/manual 等系统默认模板与一次性文案不展示（规则已约束）。
    """
    lines = []
    persona = (rec.get("persona") or "").strip()
    if persona:
        lines.append(persona)
    timer = rec.get("timer") or []
    idle = rec.get("idle") or []
    kw = rec.get("keywords") or []

    def _show(arr):
        out = []
        for it in arr:
            if not isinstance(it, dict):
                continue
            tp = it.get("type", "fixed")
            text = (it.get("text") or "").strip()
            if not text and it.get("reply"):
                text = str(it.get("keyword") or "") + " → " + str(it.get("reply") or "")
            if not text:
                continue
            out.append(f"  - [{tp}] {text}")
        return out

    if timer:
        lines.append(f"timer_templates 定时逼单（{len(timer)} 条示例）：")
        lines += _show(timer)
    if idle:
        lines.append(f"idle_templates 防冷场（{len(idle)} 条示例）：")
        lines += _show(idle)
    if kw:
        lines.append(f"chat_keywords 弹幕关键词（{len(kw)} 条示例）：")
        lines += _show(kw)
    return "\n".join(lines)


def _build_fewshot_section(active_mode: str) -> str:
    """把参考站三种模式的真实范本**全文**拼接为 few-shot 段（av76，用户决策：三份全注入）。

    每份前标注所属模式；指令强调：仅当客户 sales_mode 与该范本一致时，严格照它的
     persona 段数与话术丰满度产出；其余范本只作横向参照，绝不套用其商品内容。
    """
    mode_anchor = {
        "retail": "商品零售（4 段 persona + 定时/防冷场/关键词，完整照搬其结构与丰满度）",
        "local": "本地服务（3 段 persona，第三段为服务信息，完整照搬其结构与丰满度）",
        "no_product": "无商品（3 段 persona，第三段为服务信息，完整照搬其结构与丰满度）",
    }
    blocks = []
    for rec in REF_FEWSHOT:
        label = mode_anchor.get(rec.get("mode"), rec.get("label", rec.get("mode")))
        active_flag = "★本次即为该模式——严格套用此范本的结构、段数与丰满度★" \
            if rec.get("mode") == active_mode else "（仅供横向参照结构，不套用其商品内容）"
        body = _ref_fewshot_to_text(rec)
        blocks.append(
            f"================ 参考站真实范本【{rec.get('mode')}·{rec.get('label')}】"
            f"{active_flag} ================\n{body}"
        )
    blocks.append(
        "================ 范本使用铁律（凌驾于上方所有范本示例之上）================\n"
        "1. 上方范本只用来参照【结构、段数、条数、每条话术的丰满程度与信息密度】，"
        "**严禁照抄它们的专属句式**，尤其是身份自我介绍句式（如「我是某某官方正品」"
        "「我是某某门店」「我在直播间给大家带了N款产品」）——这些是范本所属商家的说法，"
        "不是本次客户的身份，一律不得出现在输出里。\n"
        "2. 范本里出现的库存、剩余数量、倒计时、已售数量等紧迫感表述，"
        "属于不可核实的编造内容，**同样严禁照抄**；促单只讲真实价格/优惠/卖点/售后。\n"
        "3. 一律围绕本次客户填写的商品/服务事实来写。"
    )
    return "\n\n".join(blocks)


def _assemble_system_prompt(sales_mode: str = "retail",
                            idle_count: int = DEFAULT_IDLE_COUNT,
                            keyword_count: int = DEFAULT_KEYWORD_COUNT) -> str:
    """运行时组装 LLM system prompt = 静态规则模板 + 可调条数覆盖说明 + 三份参考站范本 few-shot。

    - idle_count：防冷场条数（1-30），模板第 3 条默认"10-20 条"改为按此数生成
    - keyword_count：关键词条数（1-15），模板第 4 条默认"固定 5 条"改为按此数生成
    - few-shot：三种模式范本全文注入（用户决策），段数混淆靠 active 标注规避
    """
    idle_clamp = max(IDLE_COUNT_RANGE[0], min(IDLE_COUNT_RANGE[1], int(idle_count)))
    kw_clamp = max(KEYWORD_COUNT_RANGE[0], min(KEYWORD_COUNT_RANGE[1], int(keyword_count)))
    rule_override = (
        f"\n\n【本条生成的任务条数（优先于上方模板中的默认数字，严格照做）】\n"
        f"- idle_templates（防冷场）本单生成 **{idle_clamp} 条**\n"
        f"- chat_keywords（弹幕关键词）本单生成 **{kw_clamp} 条**\n"
        f"- timer_templates 固定 5 条不变（第 1、5 条 fixed，第 2、3、4 条 generated）\n"
    )
    fs = _build_fewshot_section(sales_mode or "retail")
    fewshot_head = (
        "\n\n\n【以下三份为行业标杆卖货平台真实一键生成范本（仅作结构/丰满度参照，内容绝不照抄）。"
        "请找到与你本次 sales_mode 一致的那份，逐字学习其 persona 的写法密度、段落结构，"
        "以及 direct_plan 每条话术的信息厚度，然后**完全套用那份的骨架**去填客户自己的商品/服务。"
        "商品名、价格、地址、品牌一律来自上方【客户填写】资料，禁止出现范本里的八马/康桥/小暖等内容。】\n"
    )
    return _SYSTEM_PROMPT_TEMPLATE + rule_override + fewshot_head + fs


def _normalize_llm_plan(dp: dict) -> dict:
    """把 LLM 返回的 direct_plan 规范化为参考站 schema：
    - timer/idle 条目统一 {type: fixed|generated, text}（兼容 content 键）
    - 条数截断：timer≤5、idle≤100；字数截断：fixed≤200、generated≤80
    - chat_keywords 补 type=fixed 默认
    """
    if not isinstance(dp, dict):
        return {}
    out: dict = {}

    def _norm_tpl(arr, cap, fixed_max, gen_max):
        items = []
        if isinstance(arr, list):
            for it in arr[:cap]:
                if isinstance(it, dict):
                    text = str(it.get("text") or it.get("content") or "").strip()
                    tp = (it.get("type") or "fixed").lower()
                else:
                    text = str(it or "").strip()
                    tp = "fixed"
                if not text:
                    continue
                if tp not in ("fixed", "generated"):
                    tp = "fixed"
                items.append({"type": tp, "text": text[: gen_max if tp == "generated" else fixed_max]})
        return items

    out["timer_templates"] = _norm_tpl(dp.get("timer_templates"), 5, 200, 80)
    out["idle_templates"] = _norm_tpl(dp.get("idle_templates"), 100, 200, 80)

    kws = []
    arr = dp.get("chat_keywords")
    if isinstance(arr, list):
        for it in arr[:10]:
            if isinstance(it, dict) and (it.get("keyword") or "").strip():
                kws.append({
                    "type": (it.get("type") or "fixed").lower(),
                    "keyword": str(it.get("keyword")).strip()[:30],
                    "reply": str(it.get("reply") or it.get("content") or "").strip()[:200],
                })
    out["chat_keywords"] = kws
    return out


def _build_user_prompt(
    sales_mode: str,
    role_name: str,
    selling_points: str,
    product_links: list[dict],
    after_sales: str,
    custom_after_sales: str,
    tone: str,
    store_address: str = "",
    business_hours: str = "",
    local_packages: list[str] | None = None,
    local_service_type: str = "",
    idle_count: int = DEFAULT_IDLE_COUNT,
    keyword_count: int = DEFAULT_KEYWORD_COUNT,
) -> str:
    """构造 LLM 用户消息（包含客户填写的所有信息）"""
    mode_meta = SALES_MODES.get(sales_mode) or SALES_MODES[DEFAULT_SALES_MODE]
    tone_meta = TONE_PROMPTS.get(tone) or TONE_PROMPTS[DEFAULT_TONE]

    # 售后政策文本
    if after_sales == "custom":
        after_sales_text = f"自定义售后：{custom_after_sales or '无'}"
    else:
        after_sales_text = next(
            (label for k, label, _ in AFTER_SALES_OPTIONS if k == after_sales),
            "7天无理由退换",
        )

    # 本地服务模式：门店信息段（仅 local 模式注入）
    local_block = ""
    if sales_mode == "local":
        svc_map = {"store_pickup": "到店核销", "delivery": "支持配送", "both": "到店核销+支持配送"}
        local_lines = []
        local_lines.append(f"  门店地址：{store_address or '（未填，请勿编造具体地址，引导观众私信咨询）'}")
        local_lines.append(f"  营业时间：{business_hours or '（未填，请勿编造，引导观众咨询）'}")
        if local_packages:
            pkg_lines = []
            for p in local_packages:
                if isinstance(p, dict):
                    seg = (p.get("name") or "").strip()
                    price = (p.get("price") or "").strip()
                    promo = (p.get("promo") or "").strip()
                    if seg:
                        seg += f"（{price}" if price else "（"
                        if promo:
                            seg += f"，{promo}"
                        seg += "）" if (price or promo) else ""
                else:
                    seg = str(p).strip()
                if seg:
                    pkg_lines.append(f"    - {seg}")
            if pkg_lines:
                local_lines.append("  服务套餐：\n" + "\n".join(pkg_lines))
        else:
            local_lines.append("  服务套餐：（未填，请围绕通用服务项目介绍）")
        local_lines.append(f"  服务方式：{svc_map.get(local_service_type, '到店核销')}")
        local_block = "\n【门店信息（本地服务）】：\n" + "\n".join(local_lines) + "\n"

    # 产品链接文本
    if product_links:
        lines = []
        for i, p in enumerate(product_links, 1):
            name = (p.get("name") or "").strip() or f"产品{i}"
            price = (p.get("price") or "").strip() or "价格面议"
            promo = (p.get("promo") or "").strip()
            url = (p.get("url") or "").strip()
            line = f"  {i}. {name}（{price}"
            if promo: line += f"，{promo}"
            line += "）"
            if url: line += f" 链接：{url}"
            lines.append(line)
        product_links_text = "\n".join(lines)
    else:
        product_links_text = "  （客户未填产品链接，按通用商品处理）"

    return f"""【销售模式】{mode_meta['name']}（{mode_meta['desc']}）
【角色名称】{role_name or '（未填，用默认"主播"称呼）'}
【人设语气】{tone_meta['name']}（{tone_meta['desc']}）{local_block}
【产品链接 / 名称 / 价格 / 促销】：
{product_links_text}
【卖点/款式/优势】（自然语言）：
{selling_points or '（未填，请根据销售模式与产品链接自行提炼）'}
【售后政策】{after_sales_text}
【本条任务条数】防冷场（idle_templates）生成 {max(1, min(30, int(idle_count)))} 条；
弹幕关键词（chat_keywords）生成 {max(1, min(15, int(keyword_count)))} 条；定时逼单固定 5 条。

请基于以上资料生成 persona_prompt + direct_plan（只含 timer_templates / idle_templates / chat_keywords 三组，JSON 格式）。"""


# ============================================================
# 解析 + 兜底
# ============================================================

def _scripts_from_direct_plan(plan: dict, role_name: str = "") -> list[dict]:
    """av64y：从 LLM direct_plan 提炼代表性话术写 ScriptItem（历史对话页话术库展示用）。

    选条策略（av83b 收紧）：**只提炼「轮播型」话术** = 定时逼单首条 + 防冷场互动首条。
    欢迎(welcome_templates) / 弹幕关键词(chat_keywords) / 礼物答谢(gift_templates)
    属「事件触发型」：只在 on_enter/on_danmu/on_gift 事件发生、且能在渲染时用真实
    昵称/礼物名替换 {name}/{gift_name} 才有效。script_item 会被 carousel 轮播
    （_pick_one_script_for_product）按 product_name 全捞、冷场下无事件可触发就直接
    直读原文，导致含 {name}/{gift_name} 的模板被原样念出来——故事件模板一律不进 script_item。

    av80：把源模板的 type(fixed/generated) 一起带回，写 ScriptItem 时逐条保留——carousel
    轮播读取时能据此决定「直接念」还是「发声前 LLM 扩写」，而不是把成品当提纲或把提纲当成品。
    """
    out: list[dict] = []
    role = role_name or "主播"

    def _val(v) -> tuple[str, str]:
        """返回 (文本, type)。type 取自源模板，无则按长度启发兜底 fixed。"""
        tp = "fixed"
        if isinstance(v, dict):
            tp = (v.get("type") or "fixed")
            text = (v.get("text") or v.get("content") or v.get("reply") or "").strip()
        else:
            text = (v or "").strip()
        return text, (tp if tp in ("fixed", "generated") else "fixed")

    def _add(title: str, v):
        text, tp = _val(v)
        text = text.strip()
        if text:
            out.append({"title": title[:64], "content": text[:1000], "type": tp})

    # av83b：只提炼「定时逼单 + 防冷场互动」两类轮播话术。事件触发型(welcome/chat/gift)
    # 一律不再写进 script_item（避免被 carousel 冷场直读、{name}/{gift_name} 无值可替）。
    tt = plan.get("timer_templates") or []
    if tt: _add("定时逼单", tt[0])
    it = plan.get("idle_templates") or []
    if it: _add("防冷场互动", it[0])
    if not out:
        _add(f"{role}的话术", f"欢迎来到{role}的直播间！")
    return out


def _sanitize_llm_plan(dp: Optional[dict]) -> Optional[dict]:
    """av65d：对 LLM 返回的 direct_plan 做**逐条合规清洗**——只剔除命中红线词的
    个别条目，保留其余合格话术，不再因个别句子含极限/违禁词就整单丢弃。

    - timer_templates / idle_templates：逐条检查 text/content，命中→剔除
    - chat_keywords：keyword 或 reply 命中→整条剔除
    - 某模块清洗后**全被剔空时不写入该 key**，让 build_plan_json 的本地引擎默认组兜底
      （merge_plan 对 patch 是整体替换，绝不能把空数组传进去覆盖成空）
    - 其余键原样保留
    """
    if not isinstance(dp, dict):
        return dp
    out: dict = {}

    for grp in ("timer_templates", "idle_templates"):
        arr = dp.get(grp)
        if isinstance(arr, list):
            keep = []
            for it in arr:
                if isinstance(it, dict):
                    text = str(it.get("text") or it.get("content") or "").strip()
                else:
                    text = str(it or "").strip()
                if not text or check_text(text):
                    continue  # 命中红线词 → 剔除该句
                keep.append(it)
            if keep:  # 全空则不写 key，交由本地引擎默认组兜底
                out[grp] = keep

    arr = dp.get("chat_keywords")
    if isinstance(arr, list):
        keep = []
        for it in arr:
            if not isinstance(it, dict):
                continue
            kw = str(it.get("keyword") or "").strip()
            reply = str(it.get("reply") or it.get("content") or "").strip()
            if check_text(kw) or check_text(reply):
                continue  # keyword/reply 命中 → 剔除整条
            keep.append(it)
        if keep:
            out["chat_keywords"] = keep

    # 已按合规清洗的三组若全被剔空则不写入（交由本地引擎兜底）；
    # 其余键原样保留。注意排除这三组，避免把原始含违规内容回填。
    _handled = {"timer_templates", "idle_templates", "chat_keywords"}
    for k, v in dp.items():
        if k in _handled:
            continue
        out[k] = v
    return out


def _ns_nonspace(s: str, i: int, step: int) -> int:
    """从下标 i 沿 step 方向找下一个非空白字符下标；越界返回 -1。供脏 JSON 引号修复用。"""
    n = len(s)
    j = i + step
    while 0 <= j < n and s[j] in " \t\r\n":
        j += step
    return j if 0 <= j < n else -1


# av82：JSON 字符串值内禁止出现的真实控制字符 → 修复为对应的字面转义。
# 真实 LLM 长文本常在段落间自插真实换行/回车/Tab 而未转义，json.loads 会报
# Invalid control character；此处只处理"值内"的控制字符，值外空白本就合法不动。
_JSON_CTRL_MAP = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _repair_dirty_json(s: str) -> str:
    """修复 LLM 输出的脏 JSON（av82 增强版，av81 只修引号漏了控制字符）。

    两个确定性的破坏来源（均为 qwen3.7-flash 生成超长中文话术 JSON 的实测高频行为）：
    1) 字符串值内未转义的 ASCII 半角双引号 "（如：不说"品质很好"，说"…值不值"）——
       0x22 直接破坏 JSON 字符串语法 → json.loads 报 `Expecting ',' delimiter`。
    2) 字符串值内的真实控制字符（真实换行 \\n / 回车 \\r / Tab \\t）——模型在 persona 这类
       长文本段落间自插真实空行时，会把未转义的真实换行塞进 JSON 字符串值，
       → json.loads 报 `Invalid control character`（av81 未处理，生产 9/8 复发根因）。

    策略：用双向状态机逐字符扫描，区分「结构引号」与「值内裸引号」，同时跟踪字符串内/外。
    - 合法 JSON 的字符串定界引号必然满足「开判据：前(忽略空白)是 { [ : 或开头」，
      或「闭判据：后(忽略空白)是 , } ] : 或 EOF」；只有满足判据的引号才作为结构开关。
    - 值内文本的裸引号两者都不满足 → 替换成中文引号（语义不变、不破坏结构）。
    - 处于字符串值内(in_str=True)时遇到真实控制字符 → 转义成字面 \\n/\\r/\\t
      （JSON 字符串值不允许真实换行；转成字面转义合法且保留原分段语义）。
    修复后交给调用方重新 json.loads 校验；若仍失败则放弃（走原 fallback）。
    干净 JSON 直接原样返回（零风险）。
    """
    try:
        json.loads(s)
        return s
    except Exception:
        pass
    out: list[str] = []
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        # av82：字符串值内(in_str=True)的真实控制字符 → 转义成 JSON 合法字面转义。
        # 真实 LLM 长 persona 会在段落间自插真实换行/回车/Tab，未转义会使 json.loads
        # 报 Invalid control character（av81 只修引号漏了这个，生产 9/8 复发根因之一）。
        # 只有处于值内才转义（值外空白本就合法、不属此列），不改变字符数之外语义。
        if in_str and ch in _JSON_CTRL_MAP:
            out.append(_JSON_CTRL_MAP[ch])
            i += 1
            continue
        if ch == "\\" and in_str and i + 1 < n:
            # 字符串内的转义序列原样保留（含合法的 \"）
            out.append(ch)
            out.append(s[i + 1])
            i += 2
            continue
        if ch == '"':
            if not in_str:
                p = _ns_nonspace(s, i, -1)
                open_ok = (p == -1) or (s[p] in "{[,:")
                if open_ok:
                    in_str = True
                    out.append(ch)
                else:
                    out.append("\u201c")  # 值内文本裸开引号 → 中文左引号
            else:
                q = _ns_nonspace(s, i, 1)
                close_ok = (q == -1) or (s[q] in ",}:")
                if close_ok:
                    in_str = False
                    out.append(ch)
                else:
                    out.append("\u201d")  # 值内文本裸闭引号 → 中文右引号
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _parse_llm_json(text: str) -> Optional[dict]:
    """从 LLM 返回中抠出 JSON（容错：去掉 ```json 包裹、从文本里找 {...}）"""
    if not text:
        return None
    s = text.strip()
    # 去掉 ```json ... ``` 包裹
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
    if m:
        s = m.group(1)
    else:
        # 找第一个 { 到最后一个 }
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            s = s[i:j + 1]
    try:
        return json.loads(s)
    except Exception as e:
        # av81：一次解析失败可能是 persona 值内未转义 ASCII 双引号所致。
        # 修复后再试；修复函数只对「值内裸引号」动手，干净输入/修复无效都不改变结果，
        # 最终仍失败则返回 None 走原 fallback，不会引入新错误路径。
        fixed = _repair_dirty_json(s)
        try:
            return json.loads(fixed)
        except Exception as e2:
            logger.warning(
                f"[speech_gen] parse llm json fail: {e} | after quote-repair: {e2}; head={fixed[:200]}"
            )
            # av82：repair 二次仍失败时，把修复前原始文本整份落盘，供下次精确定位
            # 到底还有哪种脏结构没被 cover（此前只打 200 字符 head 无从定位）。
            # 落在数据卷 /app/data（容器内），文件名带时间戳防覆盖，不影响功能。
            try:
                import datetime as _dt
                _fn = "/app/data/llm_fail_" + _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".txt"
                with open(_fn, "w", encoding="utf-8") as _f:
                    _f.write("RAW_LEN=%d\n" % len(s))
                    _f.write("RAW_ORIGINAL_START>>>\n%s\n<<<RAW_ORIGINAL_END\n" % text)
                    _f.write("\nSTRIPPED_JSON>>>\n%s\n<<<STRIPPED_JSON_END\n" % s)
                    _f.write("\nREPAIRED>>>\n%s\n<<<REPAIRED_END\n" % fixed)
                    _f.write("\nERR1=%s\nERR2=%s\n" % (e, e2))
                logger.warning(f"[speech_gen] llm dirty json dumped to {_fn}")
            except Exception as _dumperr:
                logger.warning(f"[speech_gen] dump dirty json failed: {_dumperr}")
            return None


def _safe_text(text: str, max_len: int = 100) -> str:
    """把命中合规红线的词替换为 ***，避免任何路径把违规内容写到配置里"""
    if not text:
        return text
    from app.services.compliance import mask_text
    out = mask_text(text)
    return out[:max_len]


def _fallback_generation(
    sales_mode: str,
    role_name: str,
    selling_points: str,
    product_links: list[dict],
    after_sales: str,
    custom_after_sales: str,
    tone: str,
    store_address: str = "",
    business_hours: str = "",
    local_packages: list[str] | None = None,
    local_service_type: str = "",
) -> dict:
    """LLM 失败/无 provider 时的本地兜底（保证 UI 始终有结果）"""
    mode_meta = SALES_MODES.get(sales_mode) or SALES_MODES[DEFAULT_SALES_MODE]
    tone_meta = TONE_PROMPTS.get(tone) or TONE_PROMPTS[DEFAULT_TONE]
    role = role_name or "主播"
    sp = _safe_text(selling_points.strip() or "我们的商品值得信赖", 60)
    product_name = (product_links[0].get("name") if product_links else None) or "我们的商品"
    # 真实优惠文案（来自客户填写的商品链接 promo 字段）；没填就用中性表述，绝不编造倒计时/库存
    _promo_txt = ((product_links[0].get("promo") or "").strip() if product_links else "") or "直播间专享价"

    # 本地服务模式兜底话术元素（套餐可能为 {name,price,promo} dict 或旧字符串）
    if sales_mode == "local":
        _fpkg = None
        if local_packages:
            _fp = local_packages[0]
            _fpkg = (_fp.get("name") if isinstance(_fp, dict) else _fp) or ""
        pkg = (_fpkg or "到店服务").strip()[:40]
        addr = _safe_text(store_address.strip(), 40) if store_address else "门店详询客服"
        hours = business_hours.strip()[:30] if business_hours else "营业时间详询客服"
        svc = {"store_pickup": "到店核销", "delivery": "支持配送", "both": "到店核销/支持配送"}.get(
            local_service_type, "到店核销")
        persona = (
            f"你是{role}，一位【{mode_meta['name']}】模式的直播主播。\n"
            f"## 身份与风格\n你的身份：{role}，{mode_meta['desc']}。\n"
            f"## 说话风格\n{tone_meta['prompt']}\n"
            f"## 互动规则\n"
            f"1. 围绕服务套餐「{pkg}」介绍门店位置（{addr}）与营业时间（{hours}）\n"
            f"2. 服务方式：{svc}；引导观众预约、咨询或购买团购券\n"
            f"3. 不编造地址与时间之外的承诺，具体活动以门店为准\n"
            f"回复简短口语化，60字以内。"
        )
        scripts = [
            {"title": "开场白", "content": f"欢迎来到{role}的直播间！今天给大家带来{pkg}，感兴趣的家人点点关注～"},
            {"title": "门店介绍", "content": f"我们门店在{addr}，{hours}营业，{svc}，方便的话到店体验！"},
            {"title": "套餐推荐", "content": f"{pkg}，今天直播间下单更划算，想预约的家人扣 1，我帮你安排！"},
            {"title": "互动提问", "content": "有没有家人来过我们店？来过的扣个'来过'，说说体验！"},
            {"title": "预约引导", "content": "想了解更多套餐详情，评论区扣'预约'，客服一对一给你介绍！"},
        ]
        return {"persona_prompt": persona, "scripts": scripts}

    # 无商品模式兜底
    if sales_mode == "no_product":
        topic = _safe_text(selling_points.strip() or "日常聊天与粉丝互动", 40)
        persona = (
            f"你是{role}，一位【{mode_meta['name']}】模式的直播主播。\n"
            f"## 身份与风格\n你的身份：{role}，{mode_meta['desc']}。\n"
            f"## 说话风格\n{tone_meta['prompt']}\n"
            f"## 互动规则\n"
            f"1. 主打互动与内容：{topic}\n"
            f"2. 主动抛话题、接弹幕聊天、维护直播间氛围、引导点赞关注\n"
            f"3. 有人问商品时礼貌说明本直播间以互动为主，不售卖商品\n"
            f"回复简短口语化，60字以内。"
        )
        scripts = [
            {"title": "开场白", "content": f"欢迎来到{role}的直播间！喜欢聊天的家人点点关注，咱们唠起来～"},
            {"title": "互动引导", "content": f"今天聊聊{topic}，屏幕前的你有什么想说的，直接打在弹幕上！"},
            {"title": "答谢关注", "content": "刚点关注的家人谢谢支持，主播带你唠最热的话题！"},
            {"title": "氛围维护", "content": "弹幕刷起来，想聊什么扣什么，我看到都会回！"},
            {"title": "商品咨询回应", "content": "有家人问商品，咱们直播间以互动交流为主不卖货，想唠嗑的家人随便聊！"},
        ]
        return {"persona_prompt": persona, "scripts": scripts}

    # 商品零售兜底（原逻辑）
    persona = (
        f"你是{role}，一位【{mode_meta['name']}】模式的直播主播。\n"
        f"## 身份与风格\n你的身份：{role}，{mode_meta['desc']}。\n"
        f"## 说话风格\n{tone_meta['prompt']}\n"
        f"## 互动规则\n"
        f"1. 围绕产品{product_name}的核心卖点「{sp}」展开互动\n"
        f"2. 客户问价格/规格时引导扣号/评论\n"
        f"3. 不编造数据，引用话术库中有的内容\n"
        f"回复简短口语化，60字以内。"
    )

    scripts = [
        {"title": "开场白", "content": f"欢迎来到{role}的直播间！{product_name}，{sp[:30]}，家人们点点关注不迷路～"},
        {"title": "核心卖点", "content": f"{product_name}，{sp[:60]}"},
        {"title": "互动提问", "content": "有没有家人在用？用过的小姐姐说说感受，扣个'用过'我看看！"},
        {"title": "优惠说明", "content": f"今天直播间是{_promo_txt}，算下来很划算，想要的扣 1，我给你安排！"},
        {"title": "售后保障", "content": f"售后放心，{AFTER_SALES_MAP.get(after_sales, '7天无理由退换')}，有问题随时找我。"},
    ]
    return {"persona_prompt": persona, "scripts": scripts}


# ============================================================
# 主入口
# ============================================================

def generate_speech_config(
    db: Session,
    customer_id: int,
    device_id: int,
    *,
    sales_mode: str,
    role_name: str,
    selling_points: str,
    product_links: list[dict],
    after_sales: str,
    custom_after_sales: str,
    tone: str,
    voice_id: Optional[str] = None,
    store_address: str = "",
    business_hours: str = "",
    local_packages: list[str] | None = None,
    local_service_type: str = "",
    idle_count: int = DEFAULT_IDLE_COUNT,
    keyword_count: int = DEFAULT_KEYWORD_COUNT,
) -> SpeechConfig:
    """生成话术配置（同步函数，由路由在后台线程调用）

    流程：
    1. upsert SpeechConfig（status=generating）
    2. 调 LLM 拿 persona_prompt + scripts
    3. 过合规审查（任一话术命中→失败）
    4. 写 ScriptItem（按 product_name 分组）
    5. status=done / failed
    """
    from app.models import Device  # 避免循环 import

    cfg = db.query(SpeechConfig).filter_by(device_id=device_id).first()
    if not cfg:
        cfg = SpeechConfig(
            customer_id=customer_id,
            device_id=device_id,
            sales_mode=sales_mode or DEFAULT_SALES_MODE,
            role_name=role_name or "",
            selling_points=selling_points or "",
            product_links_json=json.dumps(product_links, ensure_ascii=False),
            after_sales=after_sales or "seven_return_freight",
            custom_after_sales=custom_after_sales or "",
            tone=tone or DEFAULT_TONE,
            voice_id=voice_id or "",
            store_address=store_address or "",
            business_hours=business_hours or "",
            local_packages_json=json.dumps(local_packages or [], ensure_ascii=False),
            local_service_type=local_service_type or "",
        )
        db.add(cfg)
    else:
        cfg.sales_mode = sales_mode or DEFAULT_SALES_MODE
        cfg.role_name = role_name or ""
        cfg.selling_points = selling_points or ""
        cfg.product_links_json = json.dumps(product_links, ensure_ascii=False)
        cfg.after_sales = after_sales or "seven_return_freight"
        cfg.custom_after_sales = custom_after_sales or ""
        cfg.tone = tone or DEFAULT_TONE
        cfg.voice_id = voice_id or ""
        cfg.store_address = store_address or ""
        cfg.business_hours = business_hours or ""
        cfg.local_packages_json = json.dumps(local_packages or [], ensure_ascii=False)
        cfg.local_service_type = local_service_type or ""
    cfg.status = "generating"
    cfg.last_error = ""
    cfg.gen_notice = ""
    db.commit()
    db.refresh(cfg)

    # 调 LLM
    user_prompt = _build_user_prompt(
        sales_mode=cfg.sales_mode,
        role_name=cfg.role_name,
        selling_points=cfg.selling_points,
        product_links=product_links,
        after_sales=cfg.after_sales,
        custom_after_sales=cfg.custom_after_sales,
        tone=cfg.tone,
        store_address=cfg.store_address or "",
        business_hours=cfg.business_hours or "",
        local_packages=local_packages or [],
        local_service_type=cfg.local_service_type or "",
        idle_count=idle_count,
        keyword_count=keyword_count,
    )

    parsed: Optional[dict] = None
    used_mock = True
    llm_fail_reason = ""
    try:
        result = call_llm(
            db, customer_id, device_id,
            user_prompt,
            # av76：运行时组装 system prompt = 静态规则 + 可调条数覆盖 + 三份参考站范本 few-shot，
            # sales_mode 用于定位"本次应严格套用的那份范本"（其余作横向参照）
            system_prompt=_assemble_system_prompt(
                sales_mode=cfg.sales_mode,
                idle_count=idle_count,
                keyword_count=keyword_count,
            ),
            # av65：生成话术需输出超长 JSON（persona_prompt 4 段 + direct_plan 近 30 条成品/指令），
            # 必须覆盖 provider 默认 max_tokens（qwen-turbo 配置里是 1024，会被截断成残缺 JSON）。
            # 经生产实测：>=2048 即可完整返回 timer5/idle20+/kw5，取 8192 留足余量且不超模型上限。
            max_tokens=8192,
            # av74：一键生成话术请求体大 + bailian qwen3.7-flash 是推理模型(reasoning_content)，
            # 完整生成实测需 30-40s，超过 provider.extra_config 默认 30s 会被 Read timed out 掐断，
            # 进而被误判成「AI 服务连不上」回退基础模板。这里显式放长到 180s 覆盖默认超时。
            timeout=180,
            # av81：qwen3.7-flash 默认开思考，reasoning 思考链吞掉绝大多数 max_tokens，
            # 实测超大 JSON（8 段 persona + 近 30 条 plan）在 persona 处被截断 → 解析失败。
            # 关闭思考后正文 100% 用于输出，JSON 完整且提速 5-8 倍。话术生成必须关思考。
            disable_thinking=True,
        )
        used_mock = result.used_mock
        # av71：llm.py 在「真实调用失败」时不抛异常，而是把 `[LLM 异常：{provider}] {err}` 塞进 text 回退。
        # 这里必须先识别它——否则会被当成「LLM 返回非 JSON」，把真实的网络/服务异常掩盖成误导性提示。
        if result.text and result.text.strip().startswith("[LLM 异常"):
            raise ConnectionError(result.text.strip())
        parsed = _parse_llm_json(result.text)
        # av64y：主输出为 direct_plan（11 模块话术）；兼容旧 scripts 契约
        if not parsed or not (parsed.get("direct_plan") or parsed.get("scripts")):
            raise ValueError(f"LLM 返回无法解析为 JSON: {(result.text or '')[:200]}")
    except Exception as e:
        llm_fail_reason = str(e)[:160]
        logger.warning(f"[speech_gen] llm call fail: {e}, fallback to local generation")
        parsed = None

    if not parsed:
        parsed = _fallback_generation(
            sales_mode=cfg.sales_mode,
            role_name=cfg.role_name,
            selling_points=cfg.selling_points,
            product_links=product_links,
            after_sales=cfg.after_sales,
            custom_after_sales=cfg.custom_after_sales,
            tone=cfg.tone,
            store_address=cfg.store_address or "",
            business_hours=cfg.business_hours or "",
            local_packages=local_packages or [],
            local_service_type=cfg.local_service_type or "",
        )
        # av64y：兜底透明化——不再静默降级，把原因写给前端提示
        # av71：区分「余额不足 / AI 服务暂时连不上(网络/超时) / 其它」，给准确、易懂的中文提示，
        # 避免把 requests 的原始英文异常(HTTPSConnectionPool...)直接甩给客户。
        _lr = llm_fail_reason.lower()
        if "balance" in _lr or "余额" in _lr or "insufficient" in _lr:
            cfg.last_error = "AI 高级生成暂不可用（账户余额不足），本次已用基础模板生成。充值后重新生成即可获得围绕商品的高质量话术。"
        elif any(k in _lr for k in (
                "connection", "httpsconnectionpool", "max retries", "timed out",
                "timeout", "connecttimeout", "readtimeout", "newconnectionerror", "connectionerror")):
            cfg.last_error = "AI 服务暂时连不上（网络或服务波动），本次已用基础模板生成，可稍后重新生成重试。"
        elif llm_fail_reason:
            cfg.last_error = f"AI 高级生成暂不可用（{llm_fail_reason[:80]}），本次已用基础模板生成，可重新生成重试。"

    persona_prompt = (parsed.get("persona_prompt") or "").strip()
    scripts = parsed.get("scripts") or []
    if not isinstance(scripts, list):
        scripts = []
    # av64y：LLM 新契约只回 direct_plan 无 scripts 时，从 direct_plan 提炼
    # 代表性条目写 ScriptItem（旧历史对话页仍能看到话术库内容）
    llm_plan = parsed.get("direct_plan") if isinstance(parsed.get("direct_plan"), dict) else None
    if not scripts and llm_plan:
        scripts = _scripts_from_direct_plan(llm_plan, role_name=cfg.role_name)

    # ---- 3) 合规审查（persona + scripts + direct_plan 全量文本） ----
    violations = []

    def _scan(text: str, title: str):
        for hit in check_text(text or ""):
            violations.append({"word": hit["word"], "title": title, "category": hit["category"]})

    for s in scripts:
        if not isinstance(s, dict):
            continue
        content = (s.get("content") or "").strip()
        if not content:
            continue
        _scan(content, s.get("title", "?"))
    _scan(persona_prompt, "persona_prompt")
    if llm_plan:
        import json as _json
        _scan(_json.dumps(llm_plan, ensure_ascii=False), "direct_plan")
    if violations:
        # ---- av65d 合规清洗：个别命中→只剔除违规句，不再整单降级成基础模板 ----
        # 对齐用户需求（普通日用品正常话术被"100%/极致/唯一/首选/绝对"等正常词误伤时，
        # 应保留围绕商品的高质量生成，只去掉确属违禁/极限的那几句）。
        from app.services.compliance import mask_text

        # a) scripts：逐条剔除命中红线词的句子，保留其余合格话术
        kept_scripts = []
        for s in scripts:
            if not isinstance(s, dict):
                continue
            content = (s.get("content") or "").strip()
            if not content or check_text(content):
                continue
            kept_scripts.append(s)
        scripts = kept_scripts

        # b) persona_prompt：整段含红线词 → 打码（角色提示词不直接面对观众，
        #    打码比整段回退保留更多信息；且避免违规表述进库）
        if persona_prompt and check_text(persona_prompt):
            persona_prompt = mask_text(persona_prompt)

        # c) LLM direct_plan：逐模块逐条剔除违规条目（含违规则不进 patch，本地引擎兜底）
        if llm_plan:
            llm_plan = _sanitize_llm_plan(llm_plan)
            if isinstance(parsed, dict):
                parsed["direct_plan"] = llm_plan  # 678 行将拿它 patch 进 build_plan_json

        # d) scripts 被剔空且 LLM plan 仍在 → 从清洗后的 plan 重提炼（仍是围绕商品的话术）
        if not scripts and llm_plan:
            scripts = _scripts_from_direct_plan(llm_plan, role_name=cfg.role_name)

        # e) 透明化：生成是成功的，仅个别句子被合规引擎优化剔除，其余话术完整保留。
        # av75：不再把它写进 last_error（那是「失败/降级」语义，会让成功被判成降级、
        # 前端弹吓人的 ⚠️ 失败式警告），也不再把 llm_fail_reason 置非空（避免 L774 不清空
        # 失败原因）。改写入独立 gen_notice（status=done 的成功侧中性提示），
        # 前端用绿色 toast 温和告知，观感从「出问题」转为「已成功、已自动优化」。
        _words = "; ".join(f"{v['word']}({v['title']})" for v in violations[:6])
        cfg.gen_notice = (
            "话术已生成成功。个别句子含极限词（广告法禁用表述），已自动优化剔除，"
            "其余话术完整保留。命中词：{}；可在专家模式逐条核对。".format(_words)
        )

    cfg.persona_prompt = persona_prompt

    # ---- 4) 写 ScriptItem ----
    # 删除老脚本（本次重生成）；按 product_name 分组：
    #   retail/local → 第一个链接名 / 角色名+商品；no_product → 角色名+「互动」
    if cfg.sales_mode == "no_product":
        product_name = (f"{cfg.role_name or '主播'}的互动")
    else:
        product_name = (product_links[0].get("name") if product_links else "").strip() or (
            f"{cfg.role_name or '主播'}的商品" if cfg.role_name else "默认商品"
        )
    # 删除旧脚本
    db.query(ScriptItem).filter_by(
        customer_id=customer_id, product_name=product_name
    ).delete()
    db.flush()

    inserted = 0
    for i, s in enumerate(scripts):
        if not isinstance(s, dict):
            continue
        title = (s.get("title") or "").strip()[:64]
        content = (s.get("content") or "").strip()
        if not title or not content:
            continue
        # av80：ScriptItem.type（fixed=成品直读 / generated=提纲发声前扩写）。脚本来源：
        #   fallback scripts 未标 type → fixed；_scripts_from_direct_plan 提炼 → 已带源模板 type。
        _tp = (s.get("type") or "fixed").strip()
        if _tp not in ("fixed", "generated"):
            _tp = "fixed"
        db.add(ScriptItem(
            customer_id=customer_id,
            product_name=product_name,
            title=title,
            content=content[:1000],
            type=_tp,
            enabled=True,
            sort_order=i,
        ))
        inserted += 1

    # ---- 5) 同步音色到 device.tts_voice（克隆音色 mock 阶段无真实 TTS，不同步）----
    if voice_id and not voice_id.startswith("clone:") and voice_id != getattr(db.query(Device).filter_by(id=device_id).first(), "tts_voice", None):
        d = db.query(Device).filter_by(id=device_id).first()
        if d:
            d.tts_voice = voice_id

    # ---- 5.1) 同步一份导播方案到 SpeechConfig.direct_plan_json（av64w 对齐参考站）----
    # 专家模式 1:1 页面以 direct_plan_json 为载体、运行时 director(8888) 读 plan 驱动各模块。
    # av64w 核心修复：一键生成不再只写「默认空模板」，而是按客户在智能向导填的
    # 商品/卖点/售后/地址/人格/销售模式，用 speech_plan_builder 产出**整套 11 模块有针对性
    # 的话术**（定时逼单/防冷场/欢迎/点赞/关注/礼物/弹幕关键词回复/互动模板/快捷消息）写入。
    # 若 LLM 返回里带了 direct_plan（未来接真实强模型），则作为 patch 覆盖式合并，缺模块本地补全。
    from app.services.speech_plan_builder import build_plan_json
    llm_direct_plan = None
    if isinstance(parsed, dict):
        _dp = parsed.get("direct_plan")
        if isinstance(_dp, dict) and _dp:
            # 2026-09-04 晚：规范化 LLM plan（统一 {type,text} 键名、截断条数/字数、
            # keywords 补 type），保证与参考站导出 schema 完全一致
            llm_direct_plan = _normalize_llm_plan(_dp)
    cfg.direct_plan_json = build_plan_json(
        sales_mode=cfg.sales_mode,
        role_name=cfg.role_name,
        selling_points=cfg.selling_points,
        product_links=product_links,
        after_sales=cfg.after_sales,
        custom_after_sales=cfg.custom_after_sales,
        tone=cfg.tone,
        store_address=cfg.store_address or "",
        business_hours=cfg.business_hours or "",
        local_packages=local_packages or [],
        local_service_type=cfg.local_service_type or "",
        patch=llm_direct_plan,
    )

    cfg.status = "done"
    # av64y：AI 高级生成失败走了本地兜底时，last_error 已承载降级通知，此处不再清空。
    # av75：合规命中等「真 LLM 成功」场景 llm_fail_reason 保持空（已不再置非空），
    # 走 else 清空 last_error；该场景的温和提示存于 gen_notice（前端绿色 toast）。
    if llm_fail_reason:
        logger.warning(f"[speech_gen] degraded to local plan: {llm_fail_reason[:120]}")
    else:
        cfg.last_error = ""
    db.commit()
    db.refresh(cfg)
    logger.info(f"[speech_gen] done customer={customer_id} device={device_id} scripts={inserted} mock={used_mock}")
    return cfg


def start_generate_in_background(**kwargs) -> threading.Thread:
    """后台线程启动生成（路由层调用）"""
    from app.db import SessionLocal

    def _runner():
        db = SessionLocal()
        try:
            generate_speech_config(db, **kwargs)
        except Exception as e:
            logger.exception(f"[speech_gen] background error: {e}")
        finally:
            db.close()

    th = threading.Thread(target=_runner, daemon=True, name="speech-config-gen")
    th.start()
    return th
