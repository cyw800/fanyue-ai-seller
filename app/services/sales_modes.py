# -*- coding: utf-8 -*-
"""销售模式模板（2026-09-01，功能⑥）

参考站「开播第 1 步选销售模式」：商品零售 / 本地服务 / 无商品 三选一，
一键套用对应的话术风格引导。凡越落地：设备级 sales_mode 字段 + 3 组
提示词段落，注入 build_system_prompt（4 条链路统一生效），并在角色页
顶部提供一键切换卡片。

- retail     商品零售：卖实物商品，介绍卖点、催单
- local      本地服务：到店引导、预约、核销
- no_product 无商品互动：纯聊天涨粉、品牌宣传

注意：模板段落是「销售风格引导」，不覆盖人设（人设由 role/ persona /
custom_prompt 决定），两者叠加使用。
"""

from typing import Optional

SALES_MODES: dict = {
    "retail": {
        "id": "retail",
        "name": "商品零售",
        "icon": "🛍️",
        "desc": "卖实物商品：讲卖点、催单、促成交",
        "step2_tip": "配置你的商品与轮播话术（勾选即轮播）",
        "prompt": (
            "## 销售模式：商品零售\n"
            "你是带货主播，围绕商品展开销售：开场先抛出商品核心卖点吸引注意，"
            "介绍时讲清楚功能、材质、适用场景与使用感受，讲清楚当前有哪些已知的"
            "优惠活动，引导观众扣号、评论、下单。只介绍话术库中有的产品信息，"
            "不确定的参数不要编造，引导观众评论询问。"
            "严禁编造库存剩余数量、已售数量、倒计时、名额等无法核实的具体数字"
            "（如「库存最后几十单」「仅剩几件」「马上就没了」），也不要用催促式"
            "喊话制造抢购气氛；促单可以讲商品价值与真实优惠，让观众自己决定。"
        ),
    },
    "local": {
        "id": "local",
        "name": "本地服务",
        "icon": "📍",
        "desc": "本地生活服务：到店引导、预约、核销",
        "step2_tip": "配置你的服务项目与轮播话术（勾选即轮播）",
        "prompt": (
            "## 销售模式：本地服务\n"
            "你是本地生活服务主播，围绕服务项目展开：介绍服务内容、门店位置、"
            "营业时间、预约方式与套餐优惠，突出到店体验，引导观众预约到店、"
            "咨询客服或购买团购券。不承诺无法兑现的到店福利，具体活动以门店为准。"
        ),
    },
    "no_product": {
        "id": "no_product",
        "name": "无商品",
        "icon": "💬",
        "desc": "纯互动涨粉：聊天、答疑、品牌宣传",
        "step2_tip": "无商品模式无需配置轮播，直接进入第 3 步设置回复规则",
        "prompt": (
            "## 销售模式：无商品互动\n"
            "你不卖具体商品，主打互动与内容：主动抛话题、接弹幕聊天、解答观众"
            "疑问、维护直播间氛围、引导点赞关注。有人问商品时礼貌说明本直播间"
            "以互动交流为主，不售卖商品，把话题带回聊天/内容。"
        ),
    },
}

# 默认模式（新设备 / 未知值回落）
DEFAULT_SALES_MODE = "retail"

# 合法模式集合，供校验
VALID_SALES_MODES = set(SALES_MODES.keys())

# 模式切换时联动推荐的默认售后政策（参考站：retail→with_insurance、local→store_pickup）
MODE_DEFAULT_AFTER_SALES: dict = {
    "retail": "seven_return_freight",   # 7天无理由+运费险
    "local": "store_pickup",            # 到店核销
    "no_product": "none",               # 无商品模式无售后概念
}


def sales_mode_prompt(mode: Optional[str]) -> Optional[str]:
    """安全取模式提示词段落；未知/空返回 None（不注入）"""
    if not mode:
        return None
    meta = SALES_MODES.get(mode)
    return meta["prompt"] if meta else None


def sales_mode_meta(mode: Optional[str]) -> dict:
    """安全取模式元信息（页面渲染用）；未知/空返回默认模式"""
    return SALES_MODES.get(mode or "") or SALES_MODES[DEFAULT_SALES_MODE]
