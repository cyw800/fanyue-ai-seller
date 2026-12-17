"""pushplus 微信推送服务（功能⑨，2026-09-01）

参考站 maihuoji.cn 的「微信通知（pushplus）」能力：channel=wechat，token 用户自配，
4 个事件开关（推流异常/开播提醒/订阅到期/设备绑定）。

凡越映射（硬件绑定 + 算力计费，无订阅制）：
- bind          设备绑定成功（client.py bind_device_submit）
- onair         开播提醒（client.py live_start）
- expire        余额不足（wallet.py deduct_balance 扣到 0）
- stream_error  推流异常（main.py 设备离线监控循环）

约定：
- Customer.pushplus_token 客户在 pushplus.plus 官网获取的 token
- Customer.notify_flags 逗号分隔的开关名（空=全关）
- 推送失败只记日志不抛异常（提醒丢了不影响主流程）
"""
from __future__ import annotations

import logging

import httpx

from app.models import Customer

_log = logging.getLogger("pushplus")

PUSHPLUS_URL = "https://www.pushplus.plus/send"

# 事件名（与 Customer.notify_flags 开关保持一致）
EVENT_BIND = "bind"
EVENT_ONAIR = "onair"
EVENT_EXPIRE = "expire"
EVENT_STREAM_ERROR = "stream_error"

# 事件 → 中文名（设置页展示用）
ALL_EVENTS = {
    EVENT_BIND: "设备绑定",
    EVENT_ONAIR: "开播提醒",
    EVENT_EXPIRE: "余额不足",
    EVENT_STREAM_ERROR: "推流异常",
}

# 事件 → 设置页描述
EVENT_DESC = {
    EVENT_BIND: "设备绑定成功时微信提醒",
    EVENT_ONAIR: "AI 直播助手开播时微信提醒",
    EVENT_EXPIRE: "算力余额扣到 0 时微信提醒（参考站「订阅到期」对应）",
    EVENT_STREAM_ERROR: "直播中设备离线/推流中断时微信提醒",
}


def is_event_enabled(customer: Customer | None, event: str) -> bool:
    """某客户是否开启某开关（token 已配且 flags 包含该事件）"""
    if not customer:
        return False
    token = getattr(customer, "pushplus_token", None)
    if not token:
        return False
    flags = (getattr(customer, "notify_flags", None) or "").split(",")
    return event in flags


def send(token: str, title: str, content: str) -> bool:
    """真实推送到 pushplus（同步，不抛异常）。成功返回 True。"""
    if not token:
        return False
    try:
        resp = httpx.post(
            PUSHPLUS_URL,
            json={"token": token, "title": title, "content": content, "template": "html"},
            timeout=10.0,
        )
        data = resp.json()
        if data.get("code") == 200:
            _log.info(f"[pushplus sent] title={title!r} code=200")
            return True
        _log.warning(
            f"[pushplus failed] title={title!r} code={data.get('code')} msg={data.get('msg')}"
        )
        return False
    except Exception as e:
        _log.exception(f"[pushplus error] {e}")
        return False


def push_to_customer(db, customer_id: int, event: str, title: str, content: str) -> bool:
    """按客户开关推送；未配 token / 未开开关 / 客户不存在 → 跳过。返回是否真的发出。"""
    try:
        customer = db.query(Customer).filter_by(id=customer_id).first()
        if not customer:
            return False
        if not is_event_enabled(customer, event):
            return False
        return send(customer.pushplus_token, title, content)
    except Exception as e:
        # 推送链路任何异常都不影响主流程
        _log.exception(f"[pushplus push_to_customer error] customer={customer_id} event={event}: {e}")
        return False


def parse_flags(raw: str) -> list[str]:
    """把表单提交的开关串解析成合法事件列表（去重保序）"""
    seen: list[str] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part in ALL_EVENTS and part not in seen:
            seen.append(part)
    return seen
