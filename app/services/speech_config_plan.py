# -*- coding: utf-8 -*-
"""直播话术·导播方案（direct_plan）服务（2026-09-02）

参考站（maihuoji.cn 灵播 LingCast）的「专家模式」把一套可逐项微调的
导播配置存为一个独立实体 direct_plan，共 11 个自动化模块（分组导航三组）：

  主动播报：timer 定时逼单 ⏰ / timeAnnounce 随机报时 🕗 / idle 防冷场 💬
  互动回复：welcome 进入欢迎 👋 / chat 弹幕互动 🗨️ / like 点赞反馈 👍
            follow 关注反馈 ❤️ / gift 礼物反馈 🎁
  底层设置：base 基础设置 ⚙️ / manual 手动指挥 🎙️ / priority 模块优先级 🔢

凡越落地：一个 device 一份 SpeechConfig，专家模式的整份方案存到
SpeechConfig.direct_plan_json（Text，JSON 字符串），与参考站「每设备绑定一个
direct_plan」的语义等价。本模块负责：

  1) 默认方案（defaults，含各模块字段默认值 + 一套可用默认话术模板种子）
  2) 字段约束 field_constraints（min/max/step/最大条数/单条上限 200 字（av64y 对齐参考站），
     对齐参考站 loadDefaults 返回）
  3) 模块分组导航元数据（图标/开关字段/顺序，供前后端一致使用）
  4) 深度合并 merge_plan(base, patch)：patch 里的模块_开关/优先级/队列做浅合并，
     数组整体替换；参考站合并语义 We()
  5) 保存前校验 validate_plan()：模板超长 / 含 {变量}（定时/防冷场禁止变量）/
     含时间相关词（定时/防冷场禁止）——对齐参考站 Hl()

本模块只负责「配置的读写/默认/校验/合并」，不参与弹幕执行引擎——
但 direct_plan 绝非仅页面载体：运行时弹幕链路由 app/services/director.py(8888)
读取 SpeechConfig.direct_plan_json 按 plan 驱动（chat_keywords 命中直读固定回复等）。
智能向导「一键生成」产出整份 plan 的引擎在 app/services/speech_plan_builder.py
（build_plan_json），生成完成后由 speech_config_gen.py 落库到 direct_plan_json。
"""
from __future__ import annotations

import json
import re
from typing import Optional

# ============================================================
# 模块分组导航元数据（与参考站 zl 完全一致）
# ============================================================

PLAN_GROUPS: list[dict] = [
    {
        "label": "主动播报",
        "items": [
            {"key": "timer",         "label": "定时逼单",   "icon": "⏰", "switch": "timer_enabled"},
            {"key": "timeAnnounce",  "label": "随机报时",   "icon": "🕗", "switch": "time_announce_enabled"},
            {"key": "idle",          "label": "防冷场",     "icon": "💬", "switch": "idle_enabled"},
        ],
    },
    {
        "label": "互动回复",
        "items": [
            {"key": "welcome",       "label": "进入欢迎",   "icon": "👋", "switch": "welcome_enabled"},
            {"key": "chat",          "label": "弹幕互动",   "icon": "🗨️", "switch": "chat_enabled"},
            {"key": "like",          "label": "点赞反馈",   "icon": "👍", "switch": "like_enabled"},
            {"key": "follow",        "label": "关注反馈",   "icon": "❤️", "switch": "follow_enabled"},
            {"key": "gift",          "label": "礼物反馈",   "icon": "🎁", "switch": "gift_enabled"},
        ],
    },
    {
        "label": "底层设置",
        "items": [
            {"key": "base",          "label": "基础设置",   "icon": "⚙️", "switch": None},
            {"key": "manual",        "label": "手动指挥",   "icon": "🎙️", "switch": None},
            {"key": "priority",      "label": "模块优先级", "icon": "🔢", "switch": None},
        ],
    },
]

# 模块 key → 中文名（priority 表格用）
PLAN_MODULE_NAMES: dict = {
    "manual": "手动指挥", "gift": "礼物反馈", "welcome": "进入欢迎",
    "chat": "弹幕互动", "follow": "关注反馈", "like": "点赞反馈",
    "timer": "定时逼单", "time_announce": "随机报时", "idle": "防冷场",
}

# ============================================================
# 字段约束 field_constraints（2026-09-04 晚按参考站导出 JSON + 真实界面逐字校准）
#   参考站实锤（导出 lingcast-config-*.json + 专家模式界面文案）：
#   - 定时逼单/防冷场：固定话术 ≤200 字，生成话术 ≤80 字
#   - 定时逼单最多 5 条；防冷场最多 100 条
#   ============================================================

FIELD_CONSTRAINTS: dict = {
    # 时间类
    "timer_interval":             {"min": 30,   "max": 600,   "step": 10},
    "time_announce_min_interval": {"min": 300,  "max": 3600,  "step": 60},
    "time_announce_max_interval": {"min": 300,  "max": 3600,  "step": 60},
    "idle_interval":              {"min": 1,    "max": 300,   "step": 5},
    "welcome_interval":           {"min": 1,    "max": 300,   "step": 1},
    "chat_reply_interval":        {"min": 1,    "max": 120,   "step": 1},
    "like_reply_interval":        {"min": 1,    "max": 120,   "step": 1},
    "follow_reply_interval":      {"min": 1,    "max": 120,   "step": 1},
    "gift_reply_interval":        {"min": 1,    "max": 120,   "step": 1},
    "dedup_interval":             {"min": 30,   "max": 600,   "step": 10},
    "stale_threshold":            {"min": 5,    "max": 120,   "step": 5},
    "module_priority":            {"min": 1,    "max": 200,   "step": 5},
    # 条数/长度上限（2026-09-04 晚对齐参考站导出 JSON：
    #   生成话术上限 80 字（界面「固定话术≤200 字，生成话术≤80 字」），
    #   防冷场最多 100 条（界面「最多 100 条」）、定时逼单最多 5 条）
    "timer_templates_max_count":  5,
    "idle_templates_max_count":   100,
    "template_max_length":        200,
    "generated_template_max_length": 80,
    # 队列长度范围
    "queue_length_range":         {"min": 1,    "max": 5},
}

# ============================================================
# 默认方案 defaults
# ============================================================

# 队列上限模块（可调队列长度）
_QUEUE_KEYS = ["gift", "chat", "follow", "like", "welcome"]

# 各自动化模块默认话术模板 —— 2026-09-04 晚登录参考站实测（三种销售模式各生成一次
# 并「导出配置」比对，三份导出里 welcome/like/follow/gift/chat/manual 完全一致 →
# 它们就是参考站的默认模板，一键生成不改动）：
#   welcome 1 条 / like 1 条 / follow 1 条 / gift 3 条，chat/manual 固定文案。
# timer/idle 参考站由一键生成产出（生成前为空），凡越同样默认空、
# 由「一键生成」（LLM 或本地引擎）填充。
_DEFAULT_TIMER_TEMPLATES: list[dict] = []
_DEFAULT_IDLE_TEMPLATES: list[dict] = []
_DEFAULT_WELCOME_TEMPLATES: list[str] = [
    "{name} 进来了，称呼{name}4字简称并说欢迎你。后面不要说其他的。",
]
_DEFAULT_LIKE_TEMPLATES: list[str] = [
    "{name} 给你点了 {like_cnt} 个赞，先称呼{name}并表示感谢。",
]
_DEFAULT_FOLLOW_TEMPLATES: list[str] = [
    "{name} 关注我了，先说{name}关注我了，并感谢他。",
]
_DEFAULT_GIFT_TEMPLATES: list[str] = [
    "感谢{name}送的{gift_name}x{gift_cnt}！",
    "{name}太大气了！{gift_name}走起~",
    "哇！感谢{name}的{gift_name}，老板大气！",
]
_DEFAULT_QUICK_MESSAGES: list[str] = []

# 默认手动模板（变量 {text} = 老板指令内容）—— 参考站导出原文（无 emoji）
DEFAULT_MANUAL_TEMPLATE = "老板 说: {text}"

# 默认互动模板（chat）—— 参考站导出原文
DEFAULT_CHAT_TEMPLATE = "{name} 说：{text}，你回答问题的时候称呼 {name}的4字简称。"


def _default_plan() -> dict:
    """全新设备的默认导播方案（2026-09-04 晚按参考站导出 JSON 逐键校准）。"""
    return {
        # ---- 定时逼单 timer（参考站生成后默认关）----
        "timer_enabled": False,
        "timer_interval": 300,           # 参考站导出 300 秒
        "timer_sequential": False,         # 参考站导出 false=随机
        "timer_templates": [dict(x) for x in _DEFAULT_TIMER_TEMPLATES],
        # ---- 随机报时 timeAnnounce ----
        "time_announce_enabled": False,
        "time_announce_min_interval": 300,
        "time_announce_max_interval": 600,
        "time_announce_text": "查询当前时间并随机话术感谢直播间的朋友们",  # 后台固定，前端只读（参考站导出原文）
        # ---- 防冷场 idle ----
        "idle_enabled": True,
        "idle_interruptible": False,       # 参考站导出 false
        "idle_interval": 1,            # 参考站导出 1 秒
        "idle_sequential": False,
        "idle_templates": [dict(x) for x in _DEFAULT_IDLE_TEMPLATES],
        # ---- 进入欢迎 welcome ----
        "welcome_enabled": True,
        "welcome_interval": 30,            # 参考站导出 30 秒
        "welcome_sequential": False,
        "welcome_queue_length": 1,         # 参考站 module_queue_limits.welcome=1
        "welcome_templates": list(_DEFAULT_WELCOME_TEMPLATES),
        # ---- 弹幕互动 chat ----
        "chat_enabled": True,
        "chat_reply_interval": 5,          # 参考站导出 5 秒
        "chat_queue_length": 3,            # 参考站导出 3
        "chat_template": DEFAULT_CHAT_TEMPLATE,
        "chat_keywords": [],
        "chat_blockwords": [],
        # ---- 点赞反馈 like ----
        "like_enabled": True,
        "like_reply_interval": 30,         # 参考站导出 30 秒
        "like_sequential": False,
        "like_queue_length": 1,            # 参考站 module_queue_limits.like=1
        "like_templates": list(_DEFAULT_LIKE_TEMPLATES),
        # ---- 关注反馈 follow ----
        "follow_enabled": True,
        "follow_reply_interval": 5,        # 参考站导出 5 秒
        "follow_sequential": False,
        "follow_queue_length": 1,          # 参考站 module_queue_limits.follow=1
        "follow_templates": list(_DEFAULT_FOLLOW_TEMPLATES),
        # ---- 礼物反馈 gift ----
        "gift_enabled": True,
        "gift_reply_interval": 10,         # 参考站导出 10 秒
        "gift_sequential": False,
        "gift_queue_length": 1,            # 参考站 module_queue_limits.gift=1
        "gift_templates": list(_DEFAULT_GIFT_TEMPLATES),
        # ---- 基础设置 base ----
        "dedup_interval": 120,
        "stale_threshold": 15,
        "skip_numeric_names": False,       # 参考站导出 false
        "skip_star_names": True,
        # ---- 手动指挥 manual ----
        "manual_template": DEFAULT_MANUAL_TEMPLATE,
        "manual_quick_messages": list(_DEFAULT_QUICK_MESSAGES),
        # ---- 模块优先级 priority（值越大优先级越高；参考站导出原值）----
        "module_priorities": {
            "manual": 100, "timer": 85, "time_announce": 90,
            "gift": 75, "chat": 60, "follow": 50, "like": 40, "welcome": 30,
        },
        # ---- 模块队列上限（参考站导出：gift1/chat3/follow1/like1/welcome1）----
        "module_queue_limits": {"gift": 1, "chat": 3, "follow": 1, "like": 1, "welcome": 1},
    }


def default_plan_export() -> dict:
    """对外暴露的全新默认方案深拷贝（每次独立，避免共享同一引用被污染）。"""
    return _default_plan()


def _deep_merge_list(base, patch):
    """数组整体替换（patch 优先），对象元素做浅拷贝，防共享引用。"""
    if not isinstance(patch, list):
        return base
    out = []
    for it in patch:
        if isinstance(it, dict):
            out.append(dict(it))
        else:
            out.append(it)
    return out


def merge_plan(base: dict, patch: dict) -> dict:
    """把后端读到的方案 patch 合并进 base 默认方案。

    - 普通字段：patch 非 None 才覆盖
    - module_priorities / module_queue_limits：键级浅合并（保留 base 里 patch 未带的模块）
    - 数组：整体替换（对象元素防共享引用）
    - 跳过 field_constraints / 非 direct_plan 键
    对齐参考站 We()。
    """
    if not patch or not isinstance(patch, dict):
        return base
    out = dict(base)
    for k, v in patch.items():
        if v is None or k in ("field_constraints",):
            continue
        if k == "module_priorities" and isinstance(v, dict):
            m = dict(out.get("module_priorities") or {})
            m.update({kk: vv for kk, vv in v.items() if vv is not None})
            out[k] = m
        elif k == "module_queue_limits" and isinstance(v, dict):
            m = dict(out.get("module_queue_limits") or {})
            m.update({kk: vv for kk, vv in v.items() if vv is not None})
            out[k] = m
        elif isinstance(v, list):
            out[k] = _deep_merge_list(out.get(k), v)
        else:
            out[k] = v
    return out


# ============================================================
# 保存前校验 validate_plan（对齐参考站 Hl()）
# ============================================================

_TIME_WORDS_RE = re.compile(r"几点|几点钟|几点了|播报时间|现在时间|当前时间|什么时间|什么时候|报时|整点|准点")
_VAR_RE = re.compile(r"\{(\w+)\}")


def validate_plan(plan: dict) -> list[str]:
    """返回错误提示列表（空=通过）。逻辑对齐参考站 Hl() + av64y 上限回调 200：

    1) 手动模板 manual_template / 互动模板 chat_template 超 max_len 字（≤200）
    2) timer/idle 每条：fixed 型 ≤template_max_length(200)、generated 型 ≤200
    3) welcome/like/follow/gift 模板、快捷消息 每条字符串超 max_len 字
    4) 关键词回复的 keyword/reply 超 max_len 字
    5) timer/idle 话术含 {变量}（随机报时已单独，故不允许）
    6) timer/idle 话术含时间相关词
    """
    errs: list[str] = []
    max_len = FIELD_CONSTRAINTS["template_max_length"]            # 200（固定话术）
    gen_max = FIELD_CONSTRAINTS["generated_template_max_length"]  # 200（生成话术）

    for field, label in (("manual_template", "手动模板"), ("chat_template", "互动模板")):
        t = plan.get(field)
        if isinstance(t, str) and len(t) > max_len:
            errs.append(f"{label}不能超过{max_len}字，当前{len(t)}字")

    for field, label in (("timer_templates", "定时逼单"), ("idle_templates", "防冷场")):
        arr = plan.get(field)
        if isinstance(arr, list):
            for i, it in enumerate(arr, 1):
                if isinstance(it, dict):
                    text = (it.get("text") or "").strip()
                    itype = (it.get("type") or "fixed").lower()
                else:
                    text = str(it).strip()
                    itype = "fixed"
                limit = gen_max if itype == "generated" else max_len
                if len(text) > limit:
                    errs.append(f"{label}第{i}条{'生成' if itype=='generated' else '固定'}话术不能超过{limit}字，当前{len(text)}字")
                if _VAR_RE.search(text):
                    errs.append(f"{label}第{i}条请删除变量后重试")
                if _TIME_WORDS_RE.search(text):
                    errs.append(f"{label}第{i}条包含时间相关内容，请删除（时间播报请使用「随机报时」功能）")

    for field, label in (("welcome_templates", "欢迎"), ("like_templates", "点赞"),
                         ("follow_templates", "关注"), ("gift_templates", "礼物"),
                         ("manual_quick_messages", "快捷消息")):
        arr = plan.get(field)
        if isinstance(arr, list):
            for i, it in enumerate(arr, 1):
                if isinstance(it, str) and len(it) > max_len:
                    errs.append(f"{label}第{i}条不能超过{max_len}字，当前{len(it)}字")

    kw = plan.get("chat_keywords")
    if isinstance(kw, list):
        for i, it in enumerate(kw, 1):
            if not isinstance(it, dict):
                continue
            k = it.get("keyword") or ""
            r = it.get("reply") or ""
            if len(k) > max_len:
                errs.append(f"关键词回复第{i}条关键词不能超过{max_len}字")
            if len(r) > max_len:
                errs.append(f"关键词回复第{i}条回复不能超过{max_len}字，当前{len(r)}字")

    return errs


# ============================================================
# 序列化 / 反序列化
# ============================================================

def encode_plan(plan: dict) -> str:
    return json.dumps(plan, ensure_ascii=False)


def decode_plan(raw: Optional[str]) -> dict:
    """把 DB 里的 direct_plan_json 字符串解析为 dict；None/非法 → 默认方案。"""
    if not raw:
        return _default_plan()
    try:
        patch = json.loads(raw)
        if not isinstance(patch, dict):
            return _default_plan()
        return merge_plan(_default_plan(), patch)
    except Exception:
        return _default_plan()


def clamp_numeric(plan: dict) -> dict:
    """对时间类字段做数值兜底（避免脏数据让前端 input-number 异常）。"""
    rules = [
        ("timer_interval", "timer_interval"),
        ("time_announce_min_interval", "time_announce_min_interval"),
        ("time_announce_max_interval", "time_announce_max_interval"),
        ("idle_interval", "idle_interval"),
        ("welcome_interval", "welcome_interval"),
        ("chat_reply_interval", "chat_reply_interval"),
        ("like_reply_interval", "like_reply_interval"),
        ("follow_reply_interval", "follow_reply_interval"),
        ("gift_reply_interval", "gift_reply_interval"),
        ("dedup_interval", "dedup_interval"),
        ("stale_threshold", "stale_threshold"),
    ]
    for field, key in rules:
        c = FIELD_CONSTRAINTS.get(key)
        if not c:
            continue
        try:
            v = int(plan.get(field))
        except (TypeError, ValueError):
            continue
        plan[field] = max(c["min"], min(c["max"], v))
    # 随机报时最长/最短需倒过来保证 min<=max
    a = plan.get("time_announce_min_interval", 300)
    b = plan.get("time_announce_max_interval", 600)
    if a > b:
        plan["time_announce_min_interval"], plan["time_announce_max_interval"] = b, a
    # 布尔字段兜底
    for bfield in ("timer_enabled", "time_announce_enabled", "idle_enabled",
                   "idle_interruptible", "welcome_enabled", "chat_enabled",
                   "like_enabled", "follow_enabled", "gift_enabled",
                   "timer_sequential", "idle_sequential", "welcome_sequential",
                   "like_sequential", "follow_sequential", "gift_sequential",
                   "skip_numeric_names", "skip_star_names"):
        if bfield in plan:
            plan[bfield] = bool(plan[bfield])
    return plan
